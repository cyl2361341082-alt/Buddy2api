# Buddy2api

将 WorkBuddy（腾讯 CodeBuddy IDE）内置的 AI 模型通过 **OpenAI 兼容 API** 暴露出来，可直接接入 Cherry Studio、ChatGPT-Next-Web、Cursor、Claude Code、OpenCode 等任何支持 OpenAI API 的第三方客户端。

无需 WorkBuddy 桌面端常驻，无需公司 VPN，只要有一台云服务器就能 7×24 运行。

> **上游 API `copilot.tencent.com` 是公网 SaaS 服务，普通网络直连即可。**

---

## TL;DR（给 AI Agent 的极简部署流程）

```
1. 服务器（Linux, Python 3.10+）clone 本仓库
2. 生成强随机 PROXY_API_KEY 并写入 .env
3. 从装有 WorkBuddy 的 Windows 机器提取 token，scp 到 data/token.json
4. pip install -r requirements.txt && python server.py
5. curl /health 验证；客户端用 Authorization: Bearer <PROXY_API_KEY> 调用 /v1/chat/completions
```

详细分步流程见下方 [快速部署](#快速部署)。

---

## 工作原理

```
┌─────────────────────┐       ┌───────────────────┐       ┌─────────────────────────┐
│  客户端              │       │  Buddy2api Proxy   │       │  腾讯上游 API            │
│  (Claude Code,       │ ────▶ │  server.py         │ ────▶ │  copilot.tencent.com     │
│   Cherry Studio,     │◀──── │  FastAPI :19090     │◀──── │  /v2/chat/completions    │
│   Cursor, etc.)      │       │                    │       │                         │
└─────────────────────┘       └───────────────────┘       └─────────────────────────┘
     OpenAI 格式请求              注入 auth headers              WorkBuddy 原生 API
     Bearer YOUR_API_KEY          Bearer <JWT token>            30+ 模型可用
```

**核心逻辑：**

1. 客户端以 OpenAI 兼容格式发送请求到 proxy（端口 19090）
2. Proxy 用 `hmac.compare_digest` 常量时间校验本地 API Key，映射模型名，注入 WorkBuddy 的 JWT 认证 headers
3. 请求转发到 `copilot.tencent.com/v2/chat/completions`
4. 上游返回的流式/非流式响应被转换为 OpenAI 标准格式返回给客户端
5. Token 到期前 5 分钟自动用 refresh_token 续期，全程无需人工干预

---

## 可用模型

实测通过 proxy 可用的模型（2026-06-22 验证）：

| 系列 | 模型 ID | 说明 |
|------|---------|------|
| **DeepSeek** | `deepseek-r1` | 推理模型，支持 `reasoning_effort` 透传 |
| | `deepseek-v3` | 通用模型，稳定 |
| | `deepseek-v3.2` | |
| | `deepseek-v3-1` | |
| | `deepseek-v4-pro` | 推理模型 |
| | `deepseek-v4-flash` | 快速模型，支持 `reasoning_effort`（低/中/高/max） |
| **GLM** | `glm-4.6` | |
| | `glm-4.7` | |
| | `glm-5.0` | |
| | `glm-5.1` | |
| | `glm-5.2` | |
| | `glm-5v-turbo` | 支持视觉 |
| **Claude** | `claude-haiku-4.5` | 仅 haiku 系列可用 |
| | `claude-4.5-haiku` | |
| | `claude-4.5-haiku-thinking` | 推理模型 |
| **混元** | `hunyuan-2.0-instruct` | |
| | `hunyuan-2.0-thinking` | 推理模型 |
| | `hy3-preview` | 混元 3 预览版，推理模型 |
| **Kimi** | `kimi-k2.6` | |
| | `kimi-k2.7` | |
| **MiniMax** | `minimax-m3` | |
| **默认** | `codewise-default-model-v2` | WorkBuddy 默认路由模型 |

> **不可用模型**：Claude Opus/Sonnet、Gemini、部分 `ioa` 后缀模型需要企业授权，个人账号无法使用。

> **模型发现限制**：`/v1/models` 端点返回的列表不完整，上方表格是实测验证过的。如果 WorkBuddy 客户端里有其他模型，可以直接用模型名尝试调用，可能也能用。

---

## API 接口

### 端点列表

| 端点 | 方法 | 说明 |
|------|------|------|
| `/v1/chat/completions` | POST | 聊天补全（支持流式 `stream: true` 和非流式） |
| `/v1/models` | GET | 模型列表 |
| `/health` | GET | 健康检查（无需认证） |

### 认证方式

所有 API 请求（除 `/health`）需要在 Header 中携带 API Key，支持两种等价格式：

```
Authorization: Bearer YOUR_WB_API_KEY
X-API-Key: YOUR_WB_API_KEY
```

> **注意**：`YOUR_WB_API_KEY` 是你自己在 `.env` 中设置的 `PROXY_API_KEY`，不是 WorkBuddy 的 JWT。JWT 由 proxy 内部管理，客户端无需关心。

### 请求示例

**非流式：**

```bash
curl http://YOUR_SERVER_IP:19090/v1/chat/completions \
  -H "Authorization: Bearer YOUR_WB_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "deepseek-v3",
    "messages": [{"role": "user", "content": "hello"}],
    "max_tokens": 100
  }'
```

**流式：**

```bash
curl http://YOUR_SERVER_IP:19090/v1/chat/completions \
  -H "Authorization: Bearer YOUR_WB_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "deepseek-v3",
    "messages": [{"role": "user", "content": "hello"}],
    "max_tokens": 100,
    "stream": true
  }'
```

### 健康检查

```bash
curl http://YOUR_SERVER_IP:19090/health
# {"status":"ok","has_token":true,"expired":false}
```

| 返回字段 | 说明 |
|---------|------|
| `status: ok` | 服务正常 |
| `status: degraded` | 有问题但还能用 |
| `has_token: false` | 缺少 token，需要提取 |
| `expired: true` | token 已过期，等待自动续期或手动更新 |

---

## Token 机制

### Token 是什么

Proxy 需要一个 WorkBuddy 的 JWT access_token 才能调用上游 API。这个 token 存储在 WorkBuddy 桌面端的本地数据库中，经 Windows DPAPI 加密保护。

### Token 有效期

| Token | 有效期 | 说明 |
|-------|--------|------|
| Access Token | ~304 天 | 主认证令牌，放在 `Authorization: Bearer` header 中 |
| Refresh Token | 更长 | 用于自动续期 Access Token |

### 自动续期

Proxy 内置自动续期逻辑：Access Token 到期前 5 分钟，自动用 Refresh Token 调用上游 API 获取新 Token，**全程无需人工干预**。续期失败会回退到 CDP 提取（若有 WorkBuddy 本地调试端口）。

### 手动提取 Token（当自动续期也失效时）

Token 提取需要在安装了 WorkBuddy 的 Windows 机器上完成。核心原理：

1. 读取 `%APPDATA%\WorkBuddy\Local State` 中的 DPAPI 加密密钥
2. 用 `win32crypt.CryptUnprotectData` 解密得到 AES-256 密钥
3. 从 `%APPDATA%\WorkBuddy\User\globalStorage\state.vscdb` SQLite 数据库读取加密的 token
4. 用 AES-256-GCM 解密得到 access_token 和 refresh_token
5. 写入服务器 `/opt/workbuddy-proxy/data/token.json`

详见 [docs/token-extraction.md](docs/token-extraction.md)。

---

## 快速部署

### 前置条件

| 项目 | 要求 |
|------|------|
| 服务器 | Linux (Ubuntu 22.04+) 或 Windows，Python 3.10+ |
| 内存 | ~50MB（纯 Python），建议 890MB+ |
| 端口 | 19090（可配置） |
| 网络 | 服务器能访问 `copilot.tencent.com` |
| Token | 从一台装有 WorkBuddy 的 Windows 机器提取一次 |
| WorkBuddy 客户端 | 已登录账号、本地有 token 缓存（仅提取时需要，提取后可不常驻） |

### 路径选择

本项目支持 4 种部署方式，按场景选择：

| 方式 | 适用场景 | 文档 |
|------|---------|------|
| **systemd**（推荐） | Linux 生产服务器，开机自启 | 本节 + [docs/deployment.md](docs/deployment.md) |
| **Docker Compose** | 容器化环境、隔离部署 | [Docker 部署](#方式-bdocker-compose) |
| **PM2** | 跨平台、需要进程管理 | [ecosystem.config.cjs](ecosystem.config.cjs) |
| **裸脚本** | 本地调试、临时运行 | `start.sh` / `start.bat` |

### Python 依赖

```
fastapi>=0.115.0
uvicorn>=0.34.0
httpx>=0.28.0
pyjwt>=2.10.0
websockets>=14.0
python-dotenv>=1.0.0
```

---

### 方式 A：systemd（Linux 推荐）

#### 步骤 1 — 服务器侧：拉取代码 + 装依赖

```bash
ssh admin@YOUR_SERVER_IP
sudo mkdir -p /opt && sudo chown admin:admin /opt
cd /opt
git clone https://github.com/rocky99261/workbuddy-proxy.git workbuddy-proxy
# 若是 fork，替换为你的仓库地址
cd workbuddy-proxy

python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

> **验证**：`python -c "import fastapi, httpx, uvicorn, jwt; print('deps OK')"` 应输出 `deps OK`。

#### 步骤 2 — 生成强随机 API Key 并写入 .env

```bash
# 生成 64 字符十六进制密钥
openssl rand -hex 32
# 记下这个值，客户端调用时要用

cp .env.example .env
# 编辑 .env，把 PROXY_API_KEY= 后面填入上面生成的值
nano .env
```

`.env` 至少需要这一行（其他可保持默认或注释）：

```env
PROXY_API_KEY=<openssl rand -hex 32 生成的值>
```

> ⚠️ **必填**：自 2026-06-22 安全加固后，`PROXY_API_KEY` 无默认值。不设置会导致 `python server.py` 启动即退出。

> **验证**：`grep PROXY_API_KEY .env` 应显示非空值。

#### 步骤 3 — Windows 侧：提取 Token 并上传到服务器

在装有 WorkBuddy 的 Windows 机器上：

```powershell
# 进入项目根目录（先把项目 clone 到本地，或 scp 整个目录过来）
cd C:\path\to\workbuddy-proxy

# 创建 venv 并装依赖
python -m venv venv
.\venv\Scripts\activate
pip install -r requirements.txt
pip install pywin32          # DPAPI 解密需要

# 提取 token 并保存到 data/token.json
python extract_token.py --save
```

> **验证**：`type data\token.json` 应输出 JSON，包含 `access_token` 和 `refresh_token` 字段。

> **失败排查**：若 `extract_token.py` 报错，确认 WorkBuddy 已登录、`%APPDATA%\WorkBuddy\` 目录存在。详见 [docs/token-extraction.md](docs/token-extraction.md)。

然后把 `data/token.json` 上传到服务器：

```bash
# 在 Windows PowerShell 中执行
scp data/token.json admin@YOUR_SERVER_IP:/opt/workbuddy-proxy/data/token.json
```

#### 步骤 4 — 服务器侧：创建 systemd 服务并启动

```bash
sudo tee /etc/systemd/system/workbuddy-proxy.service > /dev/null << 'EOF'
[Unit]
Description=WorkBuddy Proxy
After=network.target

[Service]
Type=simple
User=admin
WorkingDirectory=/opt/workbuddy-proxy
EnvironmentFile=/opt/workbuddy-proxy/.env
ExecStart=/opt/workbuddy-proxy/venv/bin/python /opt/workbuddy-proxy/server.py
Restart=on-failure
RestartSec=5
Slice=app.slice
MemoryMax=150M
MemoryHigh=120M

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now workbuddy-proxy
```

> **验证**：
> ```bash
> sudo systemctl status workbuddy-proxy --no-pager      # 应为 active (running)
> sudo journalctl -u workbuddy-proxy --since "1 min ago" --no-pager  # 应有 "Starting WorkBuddy proxy" 日志
> curl -s http://127.0.0.1:19090/health                  # 应返回 {"status":"ok",...}
> ```

#### 步骤 5 — 端到端验证

```bash
# 用步骤 2 生成的 PROXY_API_KEY 替换 <KEY>
curl http://127.0.0.1:19090/v1/chat/completions \
  -H "Authorization: Bearer <KEY>" \
  -H "Content-Type: application/json" \
  -d '{"model":"deepseek-v3","messages":[{"role":"user","content":"hi"}],"max_tokens":10}'
```

应返回包含 `choices[0].message.content` 的 JSON。若返回 401，检查 `PROXY_API_KEY` 是否与 `.env` 一致；若返回 500 且日志显示 token 错误，回到步骤 3 重新提取 token。

---

### 方式 B：Docker Compose

#### 步骤 1 — 准备 .env 和 token

```bash
git clone <your-repo-or-upstream> workbuddy-proxy
cd workbuddy-proxy

cp .env.example .env
# 编辑 .env：
#   PROXY_API_KEY=<openssl rand -hex 32>
nano .env

# 把从 Windows 提取的 token.json 放到 ./data/token.json
mkdir -p data
scp admin@windows-host:/path/to/token.json data/token.json
```

#### 步骤 2 — 构建并启动

```bash
docker compose up -d --build
```

> **说明**：Dockerfile 已配置非 root 用户（`appuser`, UID 1000）运行，且不再 bake 默认 API Key。`PROXY_API_KEY` 必须通过 `.env` 注入，否则容器启动即退出。

> **验证**：
> ```bash
> docker compose ps                       # 应为 running
> docker compose logs --tail 20 wb-proxy  # 查看启动日志
> curl -s http://127.0.0.1:19090/health
> ```

#### 步骤 3 — 端到端验证

同 [方式 A 步骤 5](#步骤-5--端到端验证)。

---

### 方式 C：PM2（跨平台）

```bash
# 先完成 .env 配置和 token 上传（同方式 A 步骤 2-3）
npm install -g pm2
pm2 start ecosystem.config.cjs
pm2 save
pm2 startup    # 按提示执行返回的命令，实现开机自启
```

> **验证**：`pm2 logs workbuddy-proxy --lines 20`

---

### 方式 D：裸脚本（本地调试）

```bash
# Linux/macOS
./start.sh

# Windows
start.bat
```

脚本会自动加载 `.env`、检查依赖、首次运行时尝试 CDP 提取 token。若 `PROXY_API_KEY` 未设置会直接报错退出。

---

## 集成到 CPA（CLIProxyAPI）

如果服务器上已经运行了 CPA，可以把 Buddy2api 作为一个 channel 接入。

在 CPA 的 `config.yaml` 的 `openai-compatibility` 下添加：

```yaml
  - name: WorkBuddy
    base-url: http://127.0.0.1:19090/v1
    api-key-entries:
      - api-key: YOUR_WB_API_KEY       # 与 .env 中的 PROXY_API_KEY 一致
    models:
      - name: deepseek-v3
        alias: DeepSeek-V3
      - name: deepseek-r1
        alias: DeepSeek-R1
      - name: glm-5.2
        alias: GLM-5.2
      - name: hy3-preview
        alias: Hunyuan-3-Preview
      - name: kimi-k2.6
        alias: Kimi-K2.6
      - name: minimax-m3
        alias: MiniMax-M3
      - name: claude-haiku-4.5
        alias: Claude-Haiku-4.5
```

然后重启 CPA：`sudo systemctl restart cliproxyapi.service`

---

## 客户端接入示例

### Claude Code

```bash
export ANTHROPIC_BASE_URL=http://YOUR_SERVER_IP:19090
export ANTHROPIC_API_KEY=YOUR_WB_API_KEY
claude
```

### OpenCode

```bash
# 在 opencode.json 中配置
{
  "provider": {
    "workbuddy": {
      "type": "openai-compatible",
      "baseURL": "http://YOUR_SERVER_IP:19090/v1",
      "apiKey": "YOUR_WB_API_KEY",
      "models": {
        "deepseek-v3": { "name": "DeepSeek V3" },
        "glm-5.2": { "name": "GLM 5.2" }
      }
    }
  }
}
```

OpenCode / AI SDK 可能会发送 `developer` role 和 `content: [{"type":"text","text":"..."}]` 这类 multipart 文本。Proxy 默认会把这类纯文本消息归一化为 WorkBuddy 更容易识别的普通字符串，避免出现“接入成功但模型看不到项目上下文”的情况。

WorkBuddy 的流式响应可能以空 `finish_reason` 直接结束，AI SDK 会把它记为 `unknown`。Proxy 会补全标准结束原因；如果启用了 tools，而模型只输出“Let me check / 让我看看”这类明确承诺立即执行的短旁白却没有真正调用工具，Proxy 会把该轮标记为继续，让 OpenCode 再发起一轮并完成工具调用。该兼容修复默认开启，可用 `WB_REPAIR_ACTION_NARRATION=0` 关闭。

如果需要排查上下文是否真的发到 proxy，可临时在 `.env` 开启：

```bash
WB_DEBUG_REQUESTS=1
```

日志只会显示 `messages` 数量、roles、总字符数和 tools 数量，不会打印上下文正文。若你要转发视觉模型的多模态 `image_url` 请求，可设置 `WB_NORMALIZE_MESSAGES=0` 关闭归一化。

OpenCode 长会话可能一次发送上百条消息和十几万字符，WorkBuddy 上游可能直接返回 400。Proxy 默认会在转发前做上下文预算裁剪：保留 system 上下文和最近对话，丢弃中间较旧轮次，必要时截断超长单条消息。

```bash
# 默认值；可按模型承受能力调整
WB_MAX_PROMPT_CHARS=90000
WB_MAX_MESSAGES=80
WB_MAX_SINGLE_MESSAGE_CHARS=30000
WB_KEEP_SYSTEM_CHARS=30000
```

如果日志出现 `Trimmed upstream messages`，说明已自动裁剪。需要更保守就把 `WB_MAX_PROMPT_CHARS` 调到 `60000`；确认模型能吃更长上下文再调大。

### Cherry Studio / ChatGPT-Next-Web

在客户端设置中添加 OpenAI 兼容 provider：
- **API Base**: `http://YOUR_SERVER_IP:19090/v1`
- **API Key**: `YOUR_WB_API_KEY`
- **模型**: 从 `/v1/models` 端点获取，或手动填入上表中的模型 ID

---

## 运维管理

### 服务管理

```bash
sudo systemctl status workbuddy-proxy     # 查看状态
sudo systemctl restart workbuddy-proxy    # 重启
sudo systemctl stop workbuddy-proxy       # 停止
sudo journalctl -u workbuddy-proxy -f     # 实时日志
sudo journalctl -u workbuddy-proxy --since today  # 今日日志
```

### 配置修改

编辑 `/opt/workbuddy-proxy/.env`，修改后重启服务生效：

| 变量 | 默认值 | 必填 | 说明 |
|------|--------|------|------|
| `PROXY_PORT` | `19090` | 否 | 监听端口 |
| `PROXY_API_KEY` | （无） | **是** | 客户端认证密钥，建议 ≥32 字符。未设置则启动失败 |
| `WB_VERSION` | 自动检测 | 否 | WorkBuddy 版本号（User-Agent 用） |
| `WB_TIMEOUT` | `120` | 否 | 普通模型超时（秒） |
| `WB_REASONING_TIMEOUT` | `300` | 否 | 推理模型超时（秒） |
| `WB_REPAIR_ACTION_NARRATION` | `1` | 否 | 修复 OpenCode 在“让我检查/Let me check”旁白后提前结束的问题；设为 `0` 关闭 |
| `WB_TOKEN` | （从 token.json 读） | 否 | 手动指定 access token |
| `WB_REFRESH_TOKEN` | （从 token.json 读） | 否 | 手动指定 refresh token |
| `CDP_URL` | `http://127.0.0.1:9222` | 否 | WorkBuddy 调试端口（CDP 提取用） |

### 内存监控

```bash
sudo systemctl status workbuddy-proxy | grep Memory
# Memory: 32.6M (high: 120.0M max: 150.0M)
```

### Token 续期监控

```bash
# 查看当前 token 剩余有效期
sudo journalctl -u workbuddy-proxy | grep "expires in" | tail -1
# 示例: Token valid, expires in 303.5h
```

---

## 故障排查

| 症状 | 原因 | 解决方案 |
|------|------|---------|
| `python server.py` 启动即退出，日志显示 `PROXY_API_KEY is not set` | 未配置 API Key | 在 `.env` 中设置 `PROXY_API_KEY=<openssl rand -hex 32>` |
| `health` 返回 `degraded` | token 过期或缺失 | 重新提取 token 并上传到 `data/token.json`，重启服务 |
| 401 Unauthorized（客户端调 proxy） | `PROXY_API_KEY` 不匹配 | 检查客户端的 `Authorization: Bearer` 值是否与 `.env` 一致 |
| 401 Unauthorized（proxy 调上游） | WorkBuddy token 无效或过期 | 检查 `data/token.json`，重启服务触发续期；仍失败则重新提取 |
| 429 Rate Limit | 请求过于频繁 | 等待一段时间或降低并发 |
| 500 Internal Error | 上游 API 异常 | 查看日志，通常是临时问题 |
| Unexpected eof | proxy 崩溃或重启中 | 查看日志，`systemctl restart` |
| 模型返回 "only available for authorized users" | 需要企业授权 | 换其他可用模型 |
| 混元模型在 Claude Code 中逐字显示 | 上游 SSE chunk 粒度小 | 正常现象，不影响功能 |
| Docker 容器启动即退出 | `.env` 未挂载或 `PROXY_API_KEY` 为空 | 确认 `.env` 存在且包含 `PROXY_API_KEY` |

---

## 项目结构

```
.
├── README.md                   # 本文件
├── agent.md                    # AI Agent 操作指南 + 变更历史
├── server.py                   # 主服务（FastAPI，核心代码）
├── requirements.txt            # Python 依赖
├── .env.example                # 配置模板（PROXY_API_KEY 必填）
├── Dockerfile                  # Docker 构建文件（非 root 运行）
├── docker-compose.yml          # Docker Compose 配置
├── ecosystem.config.cjs        # PM2 配置
├── extract_token.py            # CDP 方式提取 Token（旧版 WorkBuddy）
├── extract_token_remote.py     # 远程 CDP 提取 Token
├── get_token.py                # 一键提取工具（macOS 为主）
├── start.sh / start.bat        # 启动脚本（自动加载 .env）
├── setup.bat                   # Windows 一次性环境初始化
├── data/                       # Token 文件目录（运行时生成）
├── tests/                      # 测试
├── MODEL_ANALYSIS.md           # 模型可用性测试报告
└── docs/
    ├── source-code.md          # 源代码结构与核心逻辑
    ├── token-extraction.md     # Token 提取（DPAPI 解密）完整流程
    └── deployment.md           # 从零到跑通的部署步骤
```

上游项目（proxy 源代码）：[rocky99261/workbuddy-proxy](https://github.com/rocky99261/workbuddy-proxy)

---

## 已知限制

1. **Claude Opus/Sonnet、Gemini 不可用** — 需要企业授权，个人 WorkBuddy 账号无法调用
2. **`/v1/models` 列表不完整** — proxy 返回的模型列表只是上游 API 报告的一部分，实际可用的更多
3. **混元/Kimi 模型在部分客户端中逐字显示** — 上游 API 每个 SSE 事件只吐 1-2 个中文字符
4. **Token 提取需要 Windows** — 加密基于 DPAPI，只能在安装了 WorkBuddy 的 Windows 用户下解密
5. **`reasoning_effort` 原样透传** — 客户端传的 `reasoning_effort`（low/medium/high/max）直接转发给上游，WorkBuddy 原生支持并返回 `reasoning_content` 思考流。仅当客户端未传且模型在 `REASONING_MODELS` 时，才注入默认 `reasoning.effort: medium`
6. **ToS 灰区** — proxy 伪装 WorkBuddy IDE 的请求头（`X-IDE-Type`、`User-Agent`）调用上游 API。腾讯可能检测/封禁，自用风险自担
7. **无内置 TLS** — proxy 明文监听 `0.0.0.0:19090`。生产环境应通过 Caddy/nginx 反代加 HTTPS

---

## 自定义补丁

对上游 `server.py` 做了以下修改：

### 1. 扩展 REASONING_MODELS

```python
# 原始
REASONING_MODELS = {"deepseek-r1", "deepseek-r1-0528-lkeap", "hunyuan-2.0-thinking-ioa"}

# 扩展后
REASONING_MODELS = {"deepseek-r1", "deepseek-r1-0528-lkeap", "hunyuan-2.0-thinking-ioa",
    "hunyuan-2.0-thinking", "hy3-preview", "kimi-k2.6", "kimi-k2.6-ioa",
    "kimi-k2.7", "deepseek-v4-pro", "deepseek-v4-flash", "glm-5.2"}
```

### 2. `reasoning_effort` 原样透传（思考深度可调）

WorkBuddy 上游原生认识 OpenAI 格式的 `reasoning_effort` 字段，直接透传即可
触发思考并返回 `reasoning_content` 流。不要转换成 `reasoning: {effort: ...}` 格式——实测那样会
使上游把思考内联到正文，丢失思考流。

```python
wb_body["model"] = model

# reasoning_effort 原样透传；仅当客户端未传且模型在 REASONING_MODELS 时注入默认
if "reasoning_effort" not in wb_body and model in REASONING_MODELS:
    wb_body.setdefault("reasoning", {"effort": "medium"})

access_token = await token_mgr.get_token()
```

客户端（如 opencode）侧只需给模型声明 `"reasoning": true`，即可在模型面板选择
思考深度（low/medium/high/max），请求会自动携带 `reasoning_effort` 参数。

### 3. 安全加固（2026-06-22）

- `_is_expired()` 解码失败由返回 `False` 改为 `True`（修复坏 token 永不刷新的 bug）
- API key 比较由 `!=` 改为 `hmac.compare_digest`（防时序攻击）
- `PROXY_API_KEY` 移除弱默认值 `wb-proxy-key`，启动时空值即退出
- Dockerfile 改为非 root 用户运行、不再 bake 默认 key
- 启动日志只显示 key 的前 4 + 后 4 字符，避免完整泄漏

详见 [agent.md](agent.md) 的「变更历史」小节。

---

## 许可证

上游项目：[MIT License](https://github.com/rocky99261/workbuddy-proxy)

本仓库自定义部分未单独声明许可证（继承上游 MIT 假设）。如有疑问请提交 issue。
