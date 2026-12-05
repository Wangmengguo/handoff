<div align="center">
<img src="https://raw.githubusercontent.com/dazuiba/handoff/main/docs/assets/handoff-hero.jpg" width="100%" alt="hero">

# 有了 **Handoff**，你手里的几个 coding agent 终于可以互相协作了。




| coding agent | → 派给 | 为什么 |
| :-- | :-- | :-- |
| Claude Code / Codex | **DeepSeek** | 执行性工作又快又便宜，旗舰额度留给决策 |
| DeepSeek | **Codex / Opus** | 难题借个脑子，答案带回当前会话 |

不用切来切去，也不丢上下文。

[English](README.md) · **简体中文**

</div>

## 为什么需要 handoff

如果你同时用着几家 coding agent，这些场景你一定眼熟：

- 💸 **「Claude / Codex 订阅：$20 的量太少不经用，$100 的又太贵用不起」**<br>
  — 只需一句：*「用 handoff 交给 DeepSeek 做」*。执行性工作 DeepSeek 干得又快又便宜，旗舰额度留给决策。
- 🤔 **「DeepSeek 干活时卡住了，想听听 Codex 的意见」**<br>
  — 只需一句：*「用 handoff 问问 Codex 的意见」*。不用开新终端、复述半天背景，答案带回当前会话。
- 🔁 **「想接着上次派出去的活儿继续」**<br>
  — 只需一句：*「用 handoff 接着刚才的 DeepSeek 会话继续」*。之前改过的文件、读过的代码、得出的结论全都还在。
- 🔄 **「想换个模型干活，就得重开会话、重述一遍背景」**<br>
  — 不用换。你始终留在熟悉的会话里，handoff 在中间转交任务、拿回结果。

**算笔账就明白了**：写代码、跑测试这类事务性工作，DeepSeek V4 不输 Sonnet 级模型，价格只有零头。真正稀缺、值得付订阅费的，是顶端那一两个模型（Opus / GPT-5.5）的判断力。

| 方案 | 相对单价（干同样的活） |
| --- | --- |
| Claude Sonnet | 1×（基准） |
| DeepSeek 官方 API | **1/3** |

旗舰模型负责沟通、拆解、验收；执行性工作默认可通过 Pi 复用 OpenCode Go 登录态交给 `go-deepseek`，也可以改走 DeepSeek 官方 API。这就是 handoff 的全部用法：在你的 agent 会话里说一句话。

## 快速开始

> **开始前：** 默认的 `go-deepseek` backend 需要已登录 OpenCode Go 的 Pi。没有安装 Pi 时，请明确选择其他已配置 backend。

### 1. 安装

```bash
uv tool install handoff-cli
handoff init        # 初始化配置并安装通用 skill/runner
uv tool upgrade handoff-cli   # 更新到最新版
```

### 2. 选择 DeepSeek 路由

默认的 `go-deepseek` 通过 Pi 复用 OpenCode Go 登录态，不需要额外 token；opus / codex 也复用本机 Claude Code / Codex 登录态。若要改走 DeepSeek 官方 API，在环境变量或 `~/.handoff/.env` 中设置 `DEEPSEEK_API_KEY`。

```yaml
# ~/.handoff/config.yaml —— handoff init 帮你生成
backends:
  go-deepseek:                       # ← 第一个 = 默认
    type: pi
    model: opencode-go/deepseek-v4.1-flash

  deepseek:                          # 可选的官方 API 路由
    type: claude
    model: deepseek-flash
    pro_model: deepseek-flash
    env:
      ANTHROPIC_BASE_URL: https://api.deepseek.com/anthropic
      ANTHROPIC_AUTH_TOKEN: "${DEEPSEEK_API_KEY}"
      ANTHROPIC_MODEL: "{model}"

  opus:                              # 本机 claude 登录态，零配置
    type: claude
    ...
  codex:                             # 本机 codex 登录态，零配置
    type: codex
    ...
```

### 3. 派第一个活

回到 Claude Code，对它说：

> 制定计划，用 handoff 交给 DeepSeek 执行。

Claude Code 在后台执行，Codex 把等待交给受管 runner，Pi 使用前台 bash 等待；三个宿主都会在完成后读取并验收结果。

### 4. 能派给谁

Claude Code、Codex 和 Pi 都只安装一个通用 `handoff` skill。直接说出目标即可，例如
「用 handoff 交给 DeepSeek」「用 handoff 的 codex backend 给第二意见」或
「用 handoff 交给 Opus」。用户明确指定的 backend、模型和 pro 层级不会被自动替换；
只有未指定目标或明确允许容缺时，调度者才会自主选择。

### 5. 盯进度 / 看历史

在 Claude Code 里展开后台 shell，即可查看实时进度，不占用主会话上下文。Codex 通过受管 runner 等待，Pi 则会让前台 bash 保持运行，直到 handoff 退出。三个宿主都可以用 `handoff list` 和 `handoff tail` 单独浏览历史或跟踪任务（详见下方 FAQ）。

## FAQ

<details>
<summary><b>怎么看任务列表、盯某条任务的进度？</b></summary>

<br>

派发和续接是 AI 的事（背后是 `handoff run` / `handoff resume`）；下面这两个命令给你——看列表、盯进度：

<table>
<tr>
<td width="50%" valign="top">

**`handoff list` / `handoff ls`** — 交互式 TUI，浏览全部历史任务。看 prompt 全文、实时状态、最终结果；选中按 `O` 直接把那次会话重新加载进来接着聊。

</td>
<td width="50%" valign="top">

**`handoff tail <run-id>`** — 实时跟踪某条任务的输出流，相当于盯着它干活。

</td>
</tr>
<tr>
<td valign="top">

<!-- docs/assets/list-tui.jpg — 建议 ~480 宽 — TUI 列表 + 详情视图，圈出 G/C 快捷键 -->
<img src="https://raw.githubusercontent.com/dazuiba/handoff/main/docs/assets/list-tui.jpg" width="100%" alt="handoff list 交互式 TUI">

</td>
<td valign="top">

<!-- docs/assets/tail.jpg — 建议 ~480 宽 — handoff tail 实时输出流 -->
<img src="https://raw.githubusercontent.com/dazuiba/handoff/main/docs/assets/tail.jpg" width="100%" alt="handoff tail 实时跟踪">

</td>
</tr>
</table>

</details>

<details>
<summary><b>能同时派发多个任务吗？</b></summary>

<br>

可以，但具体方式取决于宿主。Claude Code 可以同时启动多个后台任务；Codex 可以为每个任务启动独立的受管 runner，并分别等待。Pi 会在前台等待每次 handoff 调用，而且没有受管的后台完成通知，因此能否并行派发取决于 Pi 自身的 agent 或工具并发能力。

<!-- docs/assets/parallel.jpg：建议 621 宽；同一条消息派发 2～3 个并发任务，各自拿到不同 RESULT= 路径 -->
<img src="https://raw.githubusercontent.com/dazuiba/handoff/main/docs/assets/parallel.jpg" width="621" alt="并行派发多任务">

</details>

<details>
<summary><b>没有 uv / 想从源码装？</b></summary>

<br>

`pipx install handoff-cli` 或 `pip install handoff-cli` 同样可用。源码安装：

```bash
git clone https://github.com/dazuiba/handoff && cd handoff
uv tool install -e .
handoff init
```

</details>

<details>
<summary><b>怎么加一个自定义后端 / env 块怎么写？</b></summary>

<br>

`backends` 下再加一项即可，任何 Anthropic 兼容端点都行：

```yaml
backends:
  kimi:
    type: claude
    model: kimi-k3
    env:
      ANTHROPIC_BASE_URL: https://api.moonshot.cn/anthropic
      ANTHROPIC_AUTH_TOKEN: "${MOONSHOT_API_KEY}"
      ANTHROPIC_MODEL: "{model}"
```

env 块完全由你定义——你设的每个 key=value 都会在拉起 CLI 前导出为环境变量。`{model}` 替换为解析出的模型名，`${ENV_VAR}` 从当前 shell 展开。运行 `handoff env` 看各路径在哪。完整细节见 **[配置文档 →](docs/configuration.zh-CN.md)**。

</details>

<details>
<summary><b>它到底是怎么工作的？</b></summary>

<br>

1. agent 先把完整任务写入 prompt 文件。handoff 在独立上下文里拉起对应的 CLI（`claude -p` / `codex exec`），并把完整输出流式写入磁盘。
2. 等待方式由宿主决定：
   - Claude Code 把 handoff 作为后台命令运行，并在完成后收到通知。
   - Codex 把一个前台 handoff 命令交给受管的零上下文 `handoff-runner`；主会话等待 runner 返回，不自行轮询 handoff。
   - Pi 在前台 bash 调用中运行 handoff。Pi 目前没有受管的后台完成通知，因此这次调用会一直占用前台，直到 handoff 退出或超时。
3. handoff 退出后，负责等待的 shell 或 runner 返回一行 `RESULT=<结果文件路径>`。
4. agent 读取结果文件，验收实际产物，再向你汇报。
5. `RESULT=` 路径同时是这个会话的稳定句柄，之后每轮续接都指向同一个会话。

</details>

**更多文档**

- **[命令参考 →](docs/cli-reference.zh-CN.md)** — `run` / `resume` / `list` / `tail` / `env` / `init` 全部用法，run id 编码与落盘文件布局。
- **[配置文档 →](docs/configuration.zh-CN.md)** — 机制与数据两层、env 块、`${ENV}` 插值、include、自定义后端。
- **[设计说明 →](docs/design.zh-CN.md)** — skill 安装、执行策略与 RESULT= 协议细节。
- **[Remote MCP 远程闭环与多账号切换指南 →](docs/handoff-remote.zh-CN.md)** — 通过 Cloudflare Tunnel + OAuth 2.0 接入 Gemini Web / Task（Neon），以及家庭组多账号无缝接力清单。
