# Handoff-Remote 使用与多账号接力指南

`handoff-remote-mcp` 将本机 `handoff` CLI 包装为带 **OAuth 2.0（PKCE + DCR）** 鉴权的 **StreamableHTTP Remote MCP 服务**，配合 Cloudflare Tunnel（或 Tailscale Funnel）与 Rex，让云端 **Gemini Web / Gemini Task（如 Gemini 4 Neon）** 作为架构与裁决大脑，异步调度无屏 Linux 主机上的 `pi` 实施编码与 `codex` 对抗审阅，并通过 `resume` 完成多轮闭环。

---

## 1. 整体架构与安全边界

```text
Gemini Web / Task (云端 Neon)
   │  StreamableHTTP + OAuth 2.0 Bearer Token
   ▼
Cloudflare Tunnel Public Hostname (https://handoff-mcp.<your-domain>)
   │  仅转发到本地回环，不对 /mcp 和 /oauth/* 套交互式 Access 登录页
   ▼
Linux 后台机 (127.0.0.1:8798)
   ├── handoff-remote-mcp（目录白名单校验 + OAuth 2.0 + 异步调度）
   ├── Rex Server（remote-handoff 持久化会话，方便 Mac/iPhone 随时旁观接管）
   └── handoff.db + tasks/<run_id>.result.md + <repo>/.handoff-remote/state.json
```

- **不暴露裸 Shell**：网关仅提供 `remote_skill_guide`、`remote_workspace_list`、`remote_handoff_run`、`remote_handoff_resume`、`remote_handoff_status`、`remote_handoff_result`、`remote_git_diff`、`remote_handoff_abort`、`remote_workflow_state` 共 9 个受限工具。
- **目录与后端白名单**：所有 `cwd` 与 `backend` 在入口做 `realpath` 与白名单校验，越界请求直接拒绝。

---

## 2. Linux 端安装与部署

### 2.1 安装 `handoff-cli[remote]`

```bash
git clone -b agent/handoff-v4-integration https://github.com/Wangmengguo/handoff.git ~/.local/share/handoff-src
uv tool install --force -e "$HOME/.local/share/handoff-src[remote]"
```

确认 `~/.handoff/config.yaml` 中已配置好要远程调度的 backend（例如 `pi`、`codex`），并可用 `--dry-run` 校验：

```bash
handoff run --backend pi --dry-run --text test
handoff run --backend codex --dry-run --text test
```

### 2.2 初始化 OAuth 配置与白名单

```bash
handoff-remote-mcp init \
  --port 8798 \
  --public-url https://handoff-mcp.<your-domain> \
  --allowed-cwd /path/to/your/projects

handoff-remote-mcp check
```

- 交互提示输入管理员密码后，会在 `~/.handoff/remote.yaml`（权限 `0600`）写入 PBKDF2-HMAC-SHA256 口令哈希。
- 若本机同时运行其他占用常见端口的服务（如 `8787`/`8788`），请通过 `--port` 选择空闲端口。

### 2.3 配置 `systemd --user` 开机常驻

创建 `~/.config/systemd/user/handoff-remote-mcp.service`（确保 `PATH` 覆盖 `uv` / `mise` / `rex` / `pi` / `codex` 所在目录）：

```ini
[Unit]
Description=Handoff Remote StreamableHTTP OAuth MCP Server
After=network-online.target rex.service
Wants=rex.service

[Service]
Type=simple
Environment="PATH=%h/.local/share/mise/shims:%h/.local/bin:/usr/local/bin:/usr/bin:/bin"
ExecStart=%h/.local/bin/handoff-remote-mcp serve
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
```

启用并验证：

```bash
systemctl --user daemon-reload
systemctl --user enable --now handoff-remote-mcp
systemctl --user status handoff-remote-mcp --no-pager -n 10
```

---

## 3. Cloudflare Zero Trust Dashboard 配置

在 **Networks → Tunnels → 对应 Linux Tunnel → Public Hostname** 中新增一条规则：

- **Hostname**：`handoff-mcp.<your-domain>`
- **Service**：`HTTP` → `127.0.0.1:8798`
- **关键避坑**：**不要**对 `/mcp` 和 `/oauth/*` 开启需要浏览器人工登录的 Cloudflare Access 拦截（发起请求的是 Google 云端后端服务器，遇到 302 登录页会直接失败）；鉴权交由 `handoff-remote-mcp` 内置的 OAuth 2.0 + PKCE 完成。

公网连通性验证：

```bash
curl -s https://handoff-mcp.<your-domain>/healthz
# 预期返回: {"ok":true,"service":"handoff-remote"}
```

---

## 4. Gemini Web 首次绑定与持久化指令

1. **绑定连接器**：打开 `https://gemini.google.com/customize/connectors` → **自定义 → 创建自定义应用**，填入：
   - URL：`https://handoff-mcp.<your-domain>/mcp`
   - 在弹出的 `/oauth/login` 授权页输入第 2.2 步设置的管理员密码并点击 **Approve & Connect**。
2. **全部工具设为“始终允许”**：在连接器详情页将 **9 个操作**（含 `Remote skill guide`）的权限下拉均改为 **始终允许**，避免自动化循环中途因弹窗中断。
3. **配置一次生效的全局触发规则**：打开 `https://gemini.google.com/saved-info` → **+ 添加**，写入一条纯自然语言触发指令（避开方括号、路径或强制注入式关键词以免被保存校验拦截）：
   ```text
   使用 Handoff Remote 进行远程开发时，请先调用 remote_skill_guide 查看流程再按规范协作。
   ```

---

## 5. 切换家庭组 / 多 Google 账号无缝接力清单

当当前 Google 账号的 Gemini 额度耗尽，需要切换到家庭组中另一个有独立额度的 Google 账号继续工作时：

### 5.1 无需重复修改的部分（Linux 与 Cloudflare 零改动）

- Linux 上的 `handoff-remote-mcp` 服务、端口、Cloudflare Public Hostname、`~/.handoff/remote.yaml`、`/home/...` 白名单以及 `handoff` / `rex` 均**保持原样不动**。
- `handoff-remote-mcp` 内置的 SQLite OAuth 存储（`~/.handoff/remote_oauth.db`）支持多客户端与多 Token 共存：**新账号绑定时使用同一个管理员密码授权，不会顶掉或覆盖旧账号的凭证**（原账号额度恢复后可随时切回继续用）。

### 5.2 切换到新 Google 账号必做的 4 项准备

用新账号登录浏览器后，只需一次性完成以下 4 步（约 1 分钟）：

1. **核对账号前提**：确认为个人 Google 账号，且已开启 **Gemini 应用活动记录（Keep Activity）**，否则自定义连接器与 `saved-info` 可能不可用。
2. **绑定同一个 MCP 地址**：打开 `https://gemini.google.com/customize/connectors` → **自定义 → 创建自定义应用**，填入同一个 `https://handoff-mcp.<your-domain>/mcp`，输入 Linux 端同一个管理员密码完成 OAuth 授权。
3. **工具权限全部设为“始终允许”**：进入新账号下的 `Handoff Remote` 详情页，把全部 9 个操作的下拉权限设为 **始终允许**。
4. **添加 `saved-info` 触发规则**：打开 `https://gemini.google.com/saved-info` → **+ 添加**，粘贴同一句触发规则：
   ```text
   使用 Handoff Remote 进行远程开发时，请先调用 remote_skill_guide 查看流程再按规范协作。
   ```

### 5.3 跨账号无缝续接未完任务

所有源码改动、`handoff.db`（`run_id` / `session_id`）以及 `<repo>/.handoff-remote/state.json` 均持久化保存在 Linux 磁盘上。切到新账号后，无需从头再来，直接在新对话发送：

```text
@Handoff Remote 请先读取规约，并检查 <项目路径> 下的 remote_workflow_state 和 git diff，接着上一轮进度继续完成闭环。
```

**并发注意事项**：切号接力时，确保同一时间只有一个账号在对同一项目目录派单修改，避免两个窗口同时写同一份工作区造成冲突。

---

## 6. 常用运维与排障命令（Linux 端）

```bash
# 查看服务运行状态与最近日志
systemctl --user status handoff-remote-mcp --no-pager -n 20
journalctl --user -u handoff-remote-mcp -f

# 同步仓库新版本并重启（如更新了 SKILL.md，无需去 Gemini 重新绑定）
git -C ~/.local/share/handoff-src pull --ff-only
systemctl --user restart handoff-remote-mcp

# 仅修改 OAuth 密码或允许目录后重检并重启
handoff-remote-mcp check
systemctl --user restart handoff-remote-mcp
```
