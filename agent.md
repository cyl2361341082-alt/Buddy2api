# Agent 操作指南

> 本文件供 AI Agent（Claude Code、OpenCode 等）阅读，了解 Buddy2api 项目的运维操作。

## 项目概况

Buddy2api 是 WorkBuddy 的 OpenAI 兼容反向代理，部署在云服务器上，已集成到 CPA。

- **服务器**: `admin@YOUR_SERVER_IP`
- **代理服务**: `workbuddy-proxy.service`，端口 19090，app.slice，内存限制 150M
- **安装路径**: `/opt/workbuddy-proxy/`
- **上游 API**: `https://copilot.tencent.com/v2/chat/completions`
- **Token 来源**: WorkBuddy 本地应用（Windows DPAPI 加密存储）

## 常用操作

### 查看服务状态
```bash
ssh admin@YOUR_SERVER_IP 'sudo systemctl status workbuddy-proxy --no-pager'
```

### 重启服务
```bash
ssh admin@YOUR_SERVER_IP 'sudo systemctl restart workbuddy-proxy'
```

### 查看日志
```bash
ssh admin@YOUR_SERVER_IP 'sudo journalctl -u workbuddy-proxy --since "10 min ago" --no-pager'
```

### 健康检查
```bash
ssh admin@YOUR_SERVER_IP 'curl -s http://127.0.0.1:19090/health'
```

正常返回: `{"status":"ok","has_token":true,"expired":false}`

### 测试模型
```bash
curl -s http://127.0.0.1:19090/v1/chat/completions \
  -H "Authorization: Bearer YOUR_WB_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"deepseek-v3","messages":[{"role":"user","content":"hi"}],"max_tokens":5}'
```

### 查看可用模型
```bash
curl -s http://127.0.0.1:19090/v1/models \
  -H "Authorization: Bearer YOUR_WB_API_KEY" | python3 -c "import sys,json;[print(m['id']) for m in json.load(sys.stdin)['data']]"
```

## Token 续期

Token 有效期约 304 天，内置自动续期（refresh_token）。如果自动续期也失效：

1. 在 Windows 本地（有 WorkBuddy 的机器）运行解密脚本
2. 解密原理: 读取 `%APPDATA%\WorkBuddy\Local State` 的 DPAPI 密钥，解密 `state.vscdb` 中的加密 token
3. 将解密后的 `access_token` 和 `refresh_token` 写入服务器 `/opt/workbuddy-proxy/data/token.json`
4. 重启服务

详见 [token-extraction.md](docs/token-extraction.md)

## CPA 集成

CPA 配置文件: `/home/admin/cliproxyapi/config.yaml`

WorkBuddy 在 CPA 中的配置:
```yaml
- name: WorkBuddy
  base-url: http://127.0.0.1:19090/v1
  api-key-entries:
    - api-key: YOUR_WB_API_KEY
  models:
    - name: deepseek-v3
      alias: DeepSeek-V3
    # ... 更多模型
```

修改 CPA 配置后需要重启:
```bash
ssh admin@YOUR_SERVER_IP 'sudo systemctl restart cliproxyapi.service'
```

## 已知限制

1. **Claude Opus/Sonnet 不可用**: 需要企业授权，个人账号无法使用
2. **Gemini 不可用**: 同上
3. **混元模型在 Claude Code 中显示碎**: 上游 API 每个 SSE 事件只吐 1-2 个中文字符，Claude Code 逐行渲染
4. **模型列表不完整**: proxy 的 `/v1/models` 只返回部分模型，但实际可用的更多（可手动测试）

## 验证过的可用模型（28）

| 系列 | 模型 |
|------|------|
| DeepSeek | deepseek-r1, deepseek-r1-0528-lkeap, deepseek-v3, deepseek-v3.2, deepseek-v3-1, deepseek-v3-0324, deepseek-v3-0324-lkeap, deepseek-v3-1-volc, deepseek-v4-pro, deepseek-v4-flash |
| GLM | glm-4.6, glm-4.7, glm-5.0, glm-5.1, glm-5.2, glm-5v-turbo, glm-5v-turbo-ioa |
| Claude | claude-haiku-4.5, claude-4.5-haiku, claude-4.5-haiku-thinking（仅 haiku 系列） |
| 混元 | hunyuan-2.0-instruct, hunyuan-2.0-thinking, hunyuan-2.0-thinking-ioa, hy3-preview |
| Kimi | kimi-k2.6, kimi-k2.6-ioa, kimi-k2.7 |
| MiniMax | minimax-m3, minimax-m3-ioa |
| 默认 | codewise-default-model-v2 |

## 服务器上下文

- **操作系统**: Ubuntu 22.04.5 LTS
- **内存**: ~890MB（部署新服务需注意）
- **磁盘**: 20GB
- **部署规范**: 新服务放 app.slice，设置 MemoryMax/MemoryHigh，admin 用户运行

## 变更历史

### 2026-06-22 安全加固（破坏性变更）

修复 4 处高风险问题，**升级后必须显式设置 `PROXY_API_KEY`，否则启动即退出**。

| # | 文件 | 改动 | 风险 |
|---|------|------|------|
| 1 | `server.py:189-197` | `_is_expired()` 解码失败由返回 `False` 改为 `True`（+warning 日志） | 原 bug 会让坏 token 永不刷新，无限期发送上游 |
| 2 | `server.py:15-17, 457` | API key 比较由 `!=` 改为 `hmac.compare_digest`（+`import hmac`） | 防时序攻击 |
| 3 | `server.py:58, 764-774` | `PROXY_API_KEY` 默认值 `"wb-proxy-key"` → `""`；启动时空 key `sys.exit(1)`，短于 16 字符 warning；日志只显 `前4***后4` | 移除弱默认凭据 |
| 4 | `Dockerfile` | 移除 `ENV PROXY_API_KEY=wb-proxy-key`；新增非 root `appuser`(UID 1000)+`chown /app` | 防未配置即暴露 + 容器提权 |
| 5 | `.env.example` | `PROXY_API_KEY` 留空 + 标注"必填" + 附生成命令（openssl / PowerShell） | 文档对齐 |
| 6 | `docker-compose.yml` | 注释说明必须通过 `.env` 注入 `PROXY_API_KEY` | 文档对齐 |

**升级步骤**:
```bash
# 1. 生成强随机 key（任选其一）
openssl rand -hex 32
# PowerShell: -join ((48..57)+(97..102) | Get-Random -Count 64 | % {[char]$_})

# 2. 写入 .env（若之前用旧默认值 wb-proxy-key，客户端也要同步更新）
echo "PROXY_API_KEY=<生成的值>" >> /opt/workbuddy-proxy/.env

# 3. Docker 重新构建并启动
docker compose up -d --build

# 4. 验证
curl -s http://127.0.0.1:19090/health -H "Authorization: Bearer <生成的值>"
```

**回滚注意**: 若回滚到旧版本，旧版仍会用 `wb-proxy-key` 默认值——务必在 `.env` 显式设置 key，不要依赖默认值。
