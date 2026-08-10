# Token 提取流程

## 背景

WorkBuddy 的 access_token 存储在本地 Electron 应用中，使用 Electron 的 `safeStorage` API 加密（Windows 上基于 DPAPI）。项目自带的 `extract_token.py` 通过 CDP（Chrome DevTools Protocol）调用 `window.vscode.ipcRenderer.invoke()` 获取 token，但 **WorkBuddy 5.1.4+ 版本不再暴露 `ipcRenderer`**，导致原脚本失效。

## 提取原理

Token 存储路径：`%APPDATA%\WorkBuddy\User\globalStorage\state.vscdb`

这是一个 SQLite 数据库，token 存储在 `ItemTable` 表中，key 格式为：
```
secret://{"extensionId":"tencent-cloud.coding-copilot","key":"planning-genie.new.accessTokencn"}
```

value 是 Electron safeStorage 加密的 Buffer：
```json
{"type":"Buffer","data":[118,49,48,7,147,182,...]}
```

加密格式：`v10` 前缀 (3 字节) + nonce (12 字节) + AES-256-GCM 密文 + tag (16 字节)

解密密钥存储在 `%APPDATA%\WorkBuddy\Local State` 文件的 `os_crypt.encrypted_key` 字段，经 Windows DPAPI 保护。

## 提取步骤

### 前置条件

- Windows 机器上安装了 WorkBuddy 且已登录
- Python 3.10+ 环境（使用 conda `mineru` 环境）
- 需要安装: `pywin32`, `cryptography`

### Step 1: 安装依赖

```powershell
conda activate mineru
pip install pywin32 cryptography
```

### Step 2: 读取加密密钥

从 `%APPDATA%\WorkBuddy\Local State` 读取 `os_crypt.encrypted_key`：

```python
import json, base64
from pathlib import Path

local_state = json.loads(Path.home().joinpath("AppData/Roaming/WorkBuddy/Local State").read_text())
encrypted_key_b64 = local_state["os_crypt"]["encrypted_key"]
encrypted_key = base64.b64decode(encrypted_key_b64)
# 去掉 "DPAPI" 前缀 (5 字节)
encrypted_key = encrypted_key[5:]
```

### Step 3: DPAPI 解密密钥

```python
import win32crypt
decrypted_key = win32crypt.CryptUnprotectData(encrypted_key, None, None, None, 0)[1]
# decrypted_key 是 32 字节的 AES-256 密钥
```

### Step 4: 从数据库读取加密 Token

```python
import sqlite3
db = sqlite3.connect(str(Path.home() / "AppData/Roaming/WorkBuddy/User/globalStorage/state.vscdb"))
cur = db.cursor()
cur.execute("SELECT value FROM ItemTable WHERE key LIKE '%accessTokencn%'")
row = cur.fetchone()
db.close()

buf_data = json.loads(row[0])["data"]
encrypted_blob = bytes(buf_data)
```

### Step 5: AES-256-GCM 解密

```python
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

prefix = encrypted_blob[:3]   # b'v10'
nonce = encrypted_blob[3:15]  # 12 字节
ciphertext_with_tag = encrypted_blob[15:]

aesgcm = AESGCM(decrypted_key)
plaintext = aesgcm.decrypt(nonce, ciphertext_with_tag, None)
token_json = json.loads(plaintext.decode("utf-8"))
```

### Step 6: 提取 access_token 和 refresh_token

解密后的 JSON 结构：

```json
{
  "account": {"uid": "...", "nickname": "...", ...},
  "auth": {
    "accessToken": "eyJhbGci...",  // ← 这是纯 JWT
    "refreshToken": "eyJhbGci...",
    "expiresAt": 1808384367640,
    "domain": "www.codebuddy.cn"
  },
  "accessToken": "uid+eyJhbGci...",  // ← uid + JWT 格式，不用这个
  "id": "Tencent-Cloud.genie-ide-cn"
}
```

使用 `auth.accessToken` 和 `auth.refreshToken`。

### Step 7: 写入 token.json

```python
import time
token_data = {
    "access_token": token_json["auth"]["accessToken"],
    "refresh_token": token_json["auth"]["refreshToken"],
    "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
}
Path("data/token.json").write_text(json.dumps(token_data, indent=2))
```

## 完整提取脚本

```python
#!/usr/bin/env python3
"""Decrypt WorkBuddy token from safeStorage."""
import json, base64, sqlite3, sys, time
from pathlib import Path

import win32crypt
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

APPDATA = Path.home() / "AppData/Roaming"

# 1. Read AES key
local_state = json.loads((APPDATA / "WorkBuddy/Local State").read_text())
encrypted_key = base64.b64decode(local_state["os_crypt"]["encrypted_key"])[5:]
key = win32crypt.CryptUnprotectData(encrypted_key, None, None, None, 0)[1]

# 2. Read encrypted token
db = sqlite3.connect(str(APPDATA / "WorkBuddy/User/globalStorage/state.vscdb"))
row = db.execute("SELECT value FROM ItemTable WHERE key LIKE '%accessTokencn%'").fetchone()
db.close()
blob = bytes(json.loads(row[0])["data"])

# 3. Decrypt
plaintext = AESGCM(key).decrypt(blob[3:15], blob[15:], None)
data = json.loads(plaintext)

# 4. Extract
print(f"accessToken:  {data['auth']['accessToken'][:40]}...")
print(f"refreshToken: {data['auth']['refreshToken'][:40]}...")
```

## 已知问题

- **WorkBuddy 5.1.4+**: `window.vscode.ipcRenderer` 不再暴露，CDP 方式失效
- **加密方式**: safeStorage 使用 AES-256-GCM + DPAPI，仅限当前 Windows 用户
- **Token 有效期**: ~304 天，refresh_token 更长
- **自动续期**: proxy 内置自动续期逻辑，正常情况下无需手动操作
