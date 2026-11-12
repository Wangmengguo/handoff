---
name: handoff
description: 使用本机 handoff CLI 将完整任务派给已选 backend；仅在用户明确要求 handoff、外部模型派发，或项目路由规则要求时使用。Claude Code 在后台运行并在完成后验收结果。
metadata:
  handoff_protocol: 1
---

# Handoff for Claude Code

## 边界与路由

`handoff` 只负责传输任务和保存结果。是否派发、选择哪个 backend，以及最终结论，遵守全局 `CLAUDE.md`、项目规则和用户要求；不要在本 Skill 中维护 backend 型号或路由表。

- 用户明确指定 backend、模型或 `--pro` 时，必须原样使用，不得替换或降级。目标不可用时先报告；只有用户允许替代时才能改派。
- Prompt 会发送给外部模型，且 backend 可能获得工作目录写入权限。不得写入密钥；必须明确目标、工作目录、范围、约束、验收标准和验证方式。
- 真实能力以 `~/.handoff/config.yaml` 与 `handoff run --dry-run` 为准。Dry-run 不证明远端认证可用；未经明确要求，不要为探活发起付费调用。

## 新任务

1. 原子创建 prompt 文件并保存命令返回的路径，不得自行拼文件名：

   ```bash
   handoff new --backend <backend> --slug <slug> --write <<'__HF_EOF__'
   [完整任务、工作目录、范围、约束、验收与验证方式]
   __HF_EOF__
   ```

2. 使用 Claude Code 的后台命令能力启动任务：

   ```bash
   handoff run --backend <backend> --cwd <working-directory> [--pro] <PROMPT_FILE>
   ```

3. 等待后台完成通知，不要轮询。完成后读取 `.result.md`，检查实际文件、测试或其他产物，再由当前会话给出结论。只有结果缺失、为空或异常时，才读取少量 `.out.txt` 诊断。

## 续接

仅在同一任务、同一 backend、同一工作目录且首次 RUN_ID 明确时续接。先用 `handoff new --write` 创建增量 prompt，再在后台运行：

```bash
handoff resume <first-run-id> --backend <backend> --cwd <working-directory> [--pro] <NEW_PROMPT_FILE>
```

不得跨 backend、工作目录或无关任务续接；存在多个候选 RUN_ID 时先询问。向用户展示 home 下路径时缩写为 `~/.handoff/...`。
