---
name: handoff
description: 使用本机 handoff CLI 将完整任务派给已选 backend；仅在用户明确要求 handoff、外部模型派发，或项目路由规则要求时使用。Pi 通过前台 bash 等待并验收结果。
metadata:
  handoff_protocol: 1
---

# Handoff for Pi

## 边界与路由

`handoff` 只负责传输任务和保存结果。是否派发、选择哪个 backend，以及最终结论，遵守全局与项目 `AGENTS.md`、相关 handoff 文档和用户要求；不要在本 Skill 中维护 backend 型号或路由表。

- 用户明确指定 backend、模型或 `--pro` 时，必须原样使用，不得替换或降级。目标不可用时先报告；只有用户允许替代时才能改派。
- Prompt 会发送给外部模型，且 backend 可能获得工作目录写入权限。不得写入密钥；必须明确目标、工作目录、范围、约束、验收标准和验证方式。
- 真实能力以 `~/.handoff/config.yaml` 与 `handoff run --dry-run` 为准。Dry-run 不证明远端认证可用；未经明确要求，不要为探活发起付费调用。

## 新任务

在 Pi 的一次前台 bash 调用中创建 prompt 并运行任务：

```bash
PROMPT_FILE="$(handoff new --backend <backend> --slug <slug> --write <<'__HF_EOF__'
[完整任务、工作目录、范围、约束、验收与验证方式]
__HF_EOF__
)" || exit $?
handoff run --backend <backend> --cwd <working-directory> [--pro] "$PROMPT_FILE"
```

- 为 bash 设置与任务规模匹配的 `timeout`，等待命令结束。Pi 可以启动后台进程，但当前没有受管理的后台完成通知或自动续跑机制；需要在同一轮验收的任务不得放到后台后轮询。
- 读取命令返回的 `.result.md`，检查实际文件、测试或其他产物，再由当前 Pi 会话给出结论。只有命令失败、结果缺失或为空时，才读取少量 `.out.txt` 或用 `handoff tail <run-id>` 诊断。

## 续接

仅在同一任务、同一 backend、同一工作目录且首次 RUN_ID 明确时续接。先用 `handoff new --write` 创建增量 prompt，再以前台 bash 运行：

```bash
handoff resume <first-run-id> --backend <backend> --cwd <working-directory> [--pro] <NEW_PROMPT_FILE>
```

不得跨 backend、工作目录或无关任务续接；存在多个候选 RUN_ID 时先询问。超时或中断后先用 `handoff list` / `handoff tail` 确认原任务状态，不得直接重复派发。

向用户展示 home 下路径时缩写为 `~/.handoff/...`。
