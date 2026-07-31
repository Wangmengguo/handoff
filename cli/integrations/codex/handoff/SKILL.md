---
name: handoff
description: 将任务交给用户指定或调度策略选择的 handoff backend；Codex 主会话通过 handoff-runner 等待，完成后验收结果。
handoff_protocol: 1
---

# Handoff for Codex

## 模型选择优先级

- 用户明确指定 backend、模型或 `--pro` 时，必须按用户要求执行，不得替换、降级或改派。
- 只有用户没有指定时，才可依据项目或全局路由策略选择 backend。
- 指定 backend 不可用时应报告失败；只有用户明确允许容缺或替代时，才可自主选择其他 backend，并说明替代原因。

## 强制执行协议

Codex 主会话不得直接运行并轮询长时间的 `handoff run`。每次派发必须：

1. 用下列命令原子创建规范 prompt 文件并获取其路径；不要自行拼文件名：

```bash
handoff new --backend <backend> --slug <slug> --write <<'__HF_EOF__'
[完整任务、工作目录、约束和验收标准]
__HF_EOF__
```

2. 启动零上下文 `handoff-runner` agent，只发送下列元数据，不发送 prompt 正文：

```text
BACKEND=<backend>
PROMPT_FILE=~/.handoff/tasks/<run-id>.prompt.md
CWD=<working-directory>       # 可选
PRO=1                         # 可选
RESUME_RUN_ID=<first-run-id>  # 续接时可选
```

3. 使用一次足够长的 agent wait，直到 runner 返回 `RESULT=<path>`。
4. 主会话读取 `.result.md`，检查实际文件或其他产物，然后给出自己的结论。

只有 runner 失败、RESULT 无效或结果文件为空时，才读取少量 `.out.txt` 做诊断。
向用户展示 home 下路径时缩写为 `~/.handoff/...`。
