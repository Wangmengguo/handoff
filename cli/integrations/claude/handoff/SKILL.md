---
name: handoff
description: 将任务交给用户指定或调度策略选择的 handoff backend，在 Claude Code 后台执行并在完成后读取结果。
handoff_protocol: 1
---

# Handoff for Claude Code

## 模型选择优先级

- 用户明确指定 backend、模型或 `--pro` 时，必须按用户要求执行，不得替换、降级或改派。
- 只有用户没有指定时，才可依据项目或全局路由策略选择 backend。
- 指定 backend 不可用时应报告失败；只有用户明确允许容缺或替代时，才可自主选择其他 backend，并说明替代原因。

## 新任务

先创建规范 prompt 文件：

```bash
handoff new --backend <backend> --slug <不超过三个英文词> --write <<'__HF_EOF__'
[完整任务、工作目录、约束和验收标准]
__HF_EOF__
```

记住输出的 `.prompt.md` 路径，然后用 Claude Code 的后台 shell 执行：

```bash
handoff run --backend <backend> [--cwd <dir>] [--pro] <PROMPT_FILE>
```

必须后台运行。等待 Claude Code 的完成通知，不要轮询。完成后读取对应的
`.result.md`；只有结果缺失或异常时才读取 `.out.txt` 诊断。

## 续接

为后续任务再次用 `handoff new --write` 创建新的 prompt 文件，再运行：

```bash
handoff resume <首次RUN_ID> --backend <backend> [--cwd <dir>] [--pro] <NEW_PROMPT_FILE>
```

始终使用该会话第一次运行的 RUN_ID 作为续接句柄。不要自行拼文件名；向用户展示
home 下路径时缩写为 `~/.handoff/...`。
