# 设计说明

[← 返回 README](../README.zh-CN.md)

本文档解释 handoff 的几个关键设计决策。

## 为什么是一个通用 skill、三个宿主适配

Backend 是配置数据，不应为每个模型复制一份 skill。`handoff init` 因此只安装一个
通用 `handoff` 入口，但 Claude Code、Codex 与 Pi 的等待机制不同，需要各自的宿主正文：

| 宿主 | 派发与等待 |
| --- | --- |
| Claude Code | 后台 shell；依赖宿主完成通知，不主动轮询 |
| Codex | 主会话创建 prompt；零上下文 `handoff-runner` 前台等待并只返回 `RESULT=` |
| Pi | 前台 bash 等待；当前无受管理的后台完成通知或自动续跑机制 |

三个宿主共享 `handoff new`、`run`、`resume`、run ID 与结果文件协议。用户明确指定的
backend、模型或 pro 层级具有最高优先级；只有未指定目标或明确允许容缺时，宿主才可
按自己的路由策略选择替代。

安装器使用 `~/.handoff/integrations.json` 记录受管文件与内容摘要。升级只覆盖未被
用户修改的受管副本；新通用集成的目标冲突可用 `--force` 先备份再替换。
卸载只接受与当前精确目标及宿主元数据匹配的 manifest 记录；未知、损坏或
因 `PI_CODING_AGENT_DIR` 变化而迁移的记录会保留并报告冲突。旧 backend-specific
Skills 仅按 v4.0.1 的精确路径和已发布摘要退役；用户修改版一律保留并阻止
迁移，不会用 `handoff-*` 通配符处理用户资产。

## RESULT= 协议

handoff 与 AI 调用者之间的交互只靠一行文本：

```
RESULT=~/.handoff/tasks/0611-ds-03-fix-auth.result.md
```

这行同时编码了两条信息：

1. **结果文件路径**——完成后读它就拿到最终结论
2. **run_id**（`0611-ds-03-fix-auth`）——文件名主干去掉 `.result.md` 就是 run_id，它是续接的稳定句柄

协议约定：
- `RESULT=` 在任务启动时**立刻**打印到 stdout 和 stderr——调用者不等任务完成就能拿到路径
- stderr 持续输出进度（带时间戳），供人工观看或诊断
- stdout 在任务完成后打印最终结果正文（普通 shell 用户直接看到结果；AI 调用者应忽略 stdout 正文，只读 `.result.md`）
- 进度同时落盘到 `.out.txt`（与 `RESULT=` 路径同名，后缀换 `.out.txt`）
- 输入落盘到 `.prompt.md`

这个极简协议让 handoff 能对接任何能执行 shell 命令的 AI 平台——skill 只需确定结果路径，其余全部交给文件系统。

## codex 集成

handoff 的 codex backend基于对 `codex-cli 0.139.0` 的实测调研。关键结论：

### 事件流

`codex exec --json` 输出 JSONL 事件流。handoff 关心三类：

| handoff 信号 | codex 事件 |
| --- | --- |
| `session(id)` | `thread.started.thread_id` |
| `progress(text)` | `item.*` 中的 `agent_message`、`reasoning`、`command_execution` |
| `result(text)` | `turn.completed` 前最后一个 `agent_message` 的 `text` |

未知事件/类型直接跳过，容忍 minor schema drift。

### 会话续接

`codex exec resume <SESSION_ID> [PROMPT]` **不 fork**——返回相同的 `thread_id`。所以 handoff 的 session_id 稳定句柄策略对 codex 同样有效，不需要任何特殊处理。

### 自动执行

codex 默认需要确认才能执行命令。handoff 通过显式 flag 跳过所有交互：

- `--sandbox workspace-write` — 允许在工作区内编辑文件
- `--skip-git-repo-check` — handoff 可能在非 git 仓库目录工作
- `-C <cwd>` — 显式设定工作根目录

Resume 不能带 `--sandbox` / `-C`，继承原会话的设置。handoff 的 `continue_id_flags` 已正确区分两种路径。

### PTY

codex 不需要 PTY 包装——`codex exec --json` 本身就是为管道/非交互场景设计的，管道输出是干净的 JSONL。

### 认证

codex 使用自己的登录态（`~/.codex/auth.json` 或 `OPENAI_API_KEY`）——handoff 对 codex 型 backend 不设 `ANTHROPIC_*` 环境变量，也不跑 token 占位符检查。

### 流解析器

`CodexStreamParser`（`cli/stream.py`）实现了上述事件映射。codex 路径的详细启动配置见 `cli/backend_types.yaml` → `types.codex`。
