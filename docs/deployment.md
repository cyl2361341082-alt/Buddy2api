# 部署流程

## 环境要求

| 项目 | 要求 |
|------|------|
| 服务器 | Ubuntu 22.04, Python 3.10+ |
| 内存 | 最低 ~50MB（纯 Python 运行） |
| 端口 | 19090（可配置） |
| 网络 | 需要能访问 `copilot.tencent.com` |
| Token | 从 WorkBuddy 提取（见 [token-extraction.md](token-extraction.md)） |

## 部署步骤

### 1. 克隆项目

```bash
ssh admin@YOUR_SERVER_IP
cd /opt
sudo git clone https://github.com/rocky99261/workbuddy-proxy.git
sudo chown -R admin:admin /opt/workbuddy-proxy
```

### 2. 安装依赖

```bash
cd /opt/workbuddy-proxy
python3 -m venv venv
source venv/bin/activate
pip install -i https://mirrors.aliyun.com/pypi/simple/ --trusted-host mirrors.aliyun.com -r requirements.txt
```

> 使用阿里云镜像加速，服务器在国内直连 PyPI 很慢。

### 3. 配置 .env

```bash
cp .env.example .env
```

编辑 `.env`：
```
PROXY_PORT=19090
PROXY_API_KEY=wbp-<随机生成的密钥>
WB_VERSION=5.1.4
```

生成随机 API Key：
```bash
echo "wbp-$(openssl rand -hex 16)"
```

### 4. 提取并上传 Token

在 Windows 本地提取 token（见 token-extraction.md），然后上传：

```bash
scp data/token.json admin@YOUR_SERVER_IP:/opt/workbuddy-proxy/data/token.json
```

### 5. 创建 systemd 服务

```bash
sudo tee /etc/systemd/system/workbuddy-proxy.service > /dev/null << 'EOF'
[Unit]
Description=WorkBuddy Proxy - OpenAI-compatible reverse proxy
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
Environment=PATH=/opt/workbuddy-proxy/venv/bin:/usr/local/bin:/usr/bin:/bin

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable workbuddy-proxy
sudo systemctl start workbuddy-proxy
```

### 6. 验证

```bash
# 健康检查
curl http://127.0.0.1:19090/health
# 期望: {"status":"ok","has_token":true,"expired":false}

# 测试调用
curl http://127.0.0.1:19090/v1/chat/completions \
  -H "Authorization: Bearer YOUR_WB_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"deepseek-v3","messages":[{"role":"user","content":"hi"}],"max_tokens":10}'

# 查看模型列表
curl http://127.0.0.1:19090/v1/models \
  -H "Authorization: Bearer YOUR_WB_API_KEY"
```

### 7. 集成到 CPA（可选）

编辑 CPA 的 `config.yaml`，在 `openai-compatibility` 下添加：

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
      # ... 更多模型
```

重启 CPA：
```bash
sudo systemctl restart cliproxyapi.service
```

## 自定义补丁

部署后对 `server.py` 做了以下修改：

### 1. 扩展 REASONING_MODELS

```python
# 原始
REASONING_MODELS = {"deepseek-r1", "deepseek-r1-0528-lkeap", "hunyuan-2.0-thinking-ioa"}

# 修改后
REASONING_MODELS = {"deepseek-r1", "deepseek-r1-0528-lkeap", "hunyuan-2.0-thinking-ioa",
    "hunyuan-2.0-thinking", "hy3-preview", "kimi-k2.6", "kimi-k2.6-ioa",
    "kimi-k2.7", "deepseek-v4-pro", "deepseek-v4-flash", "glm-5.2"}
```

### 2. `reasoning_effort` 原样透传（思考深度可调）

WorkBuddy 上游原生认识 OpenAI 格式的 `reasoning_effort` 字段，透传即触发思考并
返回 `reasoning_content` 流。**不要**转成 `reasoning: {effort: ...}` 格式——实测会让
上游把思考内联到正文、丢失思考流。

```python
wb_body["model"] = model

# reasoning_effort 原样透传；仅缺省时为推理模型注入默认
if "reasoning_effort" not in wb_body and model in REASONING_MODELS:
    wb_body.setdefault("reasoning", {"effort": "medium"})

access_token = await token_mgr.get_token()
```

客户端侧：opencode 等客户端给模型声明 `"reasoning": true` 即可在模型面板选择
思考深度（low/medium/high/max），请求自动携带 `reasoning_effort` 参数。

## 运维

### 日志查看
```bash
sudo journalctl -u workbuddy-proxy -f            # 实时日志
sudo journalctl -u workbuddy-proxy --since today  # 今天的日志
```

### 更新代码
```bash
cd /opt/workbuddy-proxy
git pull
sudo systemctl restart workbuddy-proxy
```

### 修改配置
```bash
vi /opt/workbuddy-proxy/.env
sudo systemctl restart workbuddy-proxy
```

### 内存监控
```bash
sudo systemctl status workbuddy-proxy | grep Memory
```

## 故障排查

| 症状 | 原因 | 解决 |
|------|------|------|
| health 返回 degraded | token 过期或缺失 | 重新提取 token |
| 401 Unauthorized | token 无效 | 检查 token.json |
| 429 Rate Limit | 请求过于频繁 | 等待或降低并发 |
| 500 Internal Error | 上游 API 异常 | 查看日志，等待恢复 |
| Unexpected eof | proxy 崩溃 | 查看日志，重启服务 |
| 端口冲突 | 19090 被占用 | 修改 .env 中的 PROXY_PORT |
