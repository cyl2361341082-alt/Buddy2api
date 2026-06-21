# Buddy2api

WorkBuddy 代理服务，将 WorkBuddy 内置的 AI 模型通过 OpenAI 兼容 API 暴露，可接入 Cherry Studio、ChatGPT-Next-Web、Cursor、Claude Code、OpenCode 等第三方工具。

## 项目来源

基于 [rocky99261/workbuddy-proxy](https://github.com/rocky99261/workbuddy-proxy)，部署在云服务器并集成到 CPA（CLIProxyAPI）。

## 文档

- [agent.md](agent.md) — AI Agent 操作指南（给 AI 读的）
- [源代码说明](docs/source-code.md) — 项目源代码结构与核心逻辑
- [Token 提取流程](docs/token-extraction.md) — 从 WorkBuddy 提取 Token 的完整过程
- [部署流程](docs/deployment.md) — 从零到跑通的完整部署步骤

## 快速参考

| 项目 | 值 |
|------|-----|
| 服务端口 | `19090` |
| API Key | 见 `.env` 中的 `PROXY_API_KEY` |
| 健康检查 | `http://127.0.0.1:19090/health` |
| systemd 服务 | `workbuddy-proxy.service` (app.slice) |
| 安装路径 | `/opt/workbuddy-proxy/` |
| Token 过期 | ~304 天（自动续期） |

## 管理命令

```bash
ssh admin@YOUR_SERVER_IP

sudo systemctl status workbuddy-proxy    # 查看状态
sudo systemctl restart workbuddy-proxy   # 重启
sudo journalctl -u workbuddy-proxy -f    # 实时日志
curl http://127.0.0.1:19090/health       # 健康检查
```
