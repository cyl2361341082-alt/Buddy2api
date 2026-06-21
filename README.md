# Buddy2api

将 WorkBuddy（腾讯 CodeBuddy IDE）内置的 AI 模型通过 **OpenAI 兼容 API** 暴露出来，可直接接入 Cherry Studio、ChatGPT-Next-Web、Cursor、Claude Code、OpenCode 等任何支持 OpenAI API 的第三方客户端。

无需 WorkBuddy 桌面端常驻，无需公司 VPN，只要有一台云服务器就能 7×24 运行。

> **上游 API `copilot.tencent.com` 是公网 SaaS 服务，普通网络直连即可。**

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
2. Proxy 校验本地 API Key，映射模型名，注入 WorkBuddy 的 JWT 认证 headers
3. 请求转发到 `copilot.tencent.com/v2/chat/completions`
4. 上游返回的流式/非流式响应被转换为 OpenAI 标准格式返回给客户端
5. Token 到期前自动用 refresh_token 续期，全程无需人工干预

---

## 可用模型

实测通过 proxy 可用的模型（2026-06-22 验证）：

| 系列 | 模型 ID | 说明 |
|------|---------|------|
| **DeepSeek** | `deepseek-r1` | 推理模型，自动注入 reasoning 参数 |
| | `deepseek-v3` | 通用模型，稳定 |
| | `deepseek-v3.2` | |
| | `deepseek-v3-1` | |
| | `deepseek-v4-pro` | 推理模型 |
| | `deepseek-v4-flash` | 快速模型 |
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
| `/health` | GET | 健康检查 |

### 认证方式

所有 API 请求（除 `/health`）需要在 Header 中携带 API Key：

```
Authorization: Bearer YOUR_WB_API_KEY
```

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

Proxy 内置自动续期逻辑：Access Token 到期前 5 分钟，自动用 Refresh Token 调用上游 API 获取新 Token，**全程无需人工干预**。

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
| 服务器 | Linux (Ubuntu 22.04+)，Python 3.10+ |
| 内存 | ~50MB（纯 Python），建议 890MB+ |
| 端口 | 19090（可配置） |
| 网络 | 能访问 `copilot.tencent.com` |
| Token | 从 WorkBuddy 提取一次即可 |

### Python 依赖

```
fastapi>=0.115.0
uvicorn>=0.34.0
httpx>=0.28.0
pyjwt>=2.10.0
websockets>=14.0
python-dotenv>=1.0.0
```

### 部署命令

```bash
# 1. 克隆项目
ssh admin@YOUR_SERVER_IP
cd /opt
sudo git clone https://github.com/rocky99261/workbuddy-proxy.git
sudo chown -R admin:admin /opt/workbuddy-proxy
cd /opt/workbuddy-proxy

# 2. 安装依赖
python3 -m venv venv
source venv/bin/activate
pip install -i https://mirrors.aliyun.com/pypi/simple/ -r requirements.txt

# 3. 配置
cp .env.example .env
# 编辑 .env，设置 PROXY_API_KEY 和 WB_VERSION

# 4. 上传 token（从本地 WorkBuddy 提取后）
# scp data/token.json admin@YOUR_SERVER_IP:/opt/workbuddy-proxy/data/token.json

# 5. 创建 systemd 服务
sudo tee /etc/systemd/system/workbuddy-proxy.service > /dev/null << 'EOF'
[Unit]
Description=WorkBuddy Proxy
After=network.target

[Service]
Type=simple
User=admin
WorkingDirectory=/opt/workbuddy-proxy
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

# 6. 验证
curl http://127.0.0.1:19090/health
```

详见 [docs/deployment.md](docs/deployment.md)。

---

## 集成到 CPA（CLIProxyAPI）

如果服务器上已经运行了 CPA，可以把 Buddy2api 作为一个 channel 接入。

在 CPA 的 `config.yaml` 的 `openai-compatibility` 下添加：

```yaml
  - name: WorkBuddy
    base-url: http://127.0.0.1:19090/v1
    api-key-entries:
      - api-key: YOUR_WB_API_KEY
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

编辑 `/opt/workbuddy-proxy/.env`：

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `PROXY_PORT` | `19090` | 监听端口 |
| `PROXY_API_KEY` | `wb-proxy-key` | 客户端认证密钥 |
| `WB_VERSION` | 自动检测 | WorkBuddy 版本号（User-Agent 用） |
| `WB_TIMEOUT` | `120` | 普通模型超时（秒） |
| `WB_REASONING_TIMEOUT` | `300` | 推理模型超时（秒） |

### 内存监控

```bash
sudo systemctl status workbuddy-proxy | grep Memory
# Memory: 32.6M (high: 120.0M max: 150.0M)
```

---

## 故障排查

| 症状 | 原因 | 解决方案 |
|------|------|---------|
| `health` 返回 `degraded` | token 过期或缺失 | 重新提取 token 并上传 |
| 401 Unauthorized | token 无效或过期 | 检查 `data/token.json`，重启服务 |
| 429 Rate Limit | 请求过于频繁 | 等待一段时间或降低并发 |
| 500 Internal Error | 上游 API 异常 | 查看日志，通常是临时问题 |
| Unexpected eof | proxy 崩溃或重启中 | 查看日志，`systemctl restart` |
| 模型返回 "only available for authorized users" | 需要企业授权 | 换其他可用模型 |
| 混元模型在 Claude Code 中逐字显示 | 上游 SSE chunk 粒度小 | 正常现象，不影响功能 |

---

## 项目结构

```
.
├── README.md                   # 本文件
├── agent.md                    # AI Agent 操作指南
├── server.py                   # 主服务（FastAPI，核心代码）
├── requirements.txt            # Python 依赖
├── .env.example                # 配置模板
├── Dockerfile                  # Docker 构建文件
├── docker-compose.yml          # Docker Compose 配置
├── ecosystem.config.cjs        # PM2 配置
├── extract_token.py            # CDP 方式提取 Token（旧版 WorkBuddy）
├── extract_token_remote.py     # 远程 CDP 提取 Token
├── get_token.py                # 一键提取工具（macOS 为主）
├── start.sh / start.bat        # 启动脚本
├── data/                       # Token 文件目录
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
5. **推理模型自动注入 reasoning 参数** — proxy 会自动给 `REASONING_MODELS` 集合中的模型添加 `reasoning.effort: medium`，不需要客户端侧处理

---

## 自定义补丁

对上游 `server.py` 做了两处修改：

### 1. 扩展 REASONING_MODELS

```python
# 原始
REASONING_MODELS = {"deepseek-r1", "deepseek-r1-0528-lkeap", "hunyuan-2.0-thinking-ioa"}

# 扩展后
REASONING_MODELS = {"deepseek-r1", "deepseek-r1-0528-lkeap", "hunyuan-2.0-thinking-ioa",
    "hunyuan-2.0-thinking", "hy3-preview", "kimi-k2.6", "kimi-k2.6-ioa",
    "kimi-k2.7", "deepseek-v4-pro", "glm-5.2"}
```

### 2. 自动注入 reasoning 参数

```python
wb_body["model"] = model

# 思维模型自动注入 reasoning 参数
if model in REASONING_MODELS:
    wb_body.setdefault("reasoning", {"effort": "medium"})

access_token = await token_mgr.get_token()
```

---

## 许可证

上游项目：[MIT License](https://github.com/rocky99261/workbuddy-proxy)
