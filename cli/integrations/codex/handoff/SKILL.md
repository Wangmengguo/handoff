---
name: handoff
description: 使用本机 handoff CLI 将完整任务派给已选 backend；仅在用户明确要求 handoff、外部模型派发，或项目路由规则要求时使用。Codex 通过 handoff-runner 等待并验收结果。
metadata:
  handoff_protocol: 1
---

# Handoff for Codex

## 边界与路由

`handoff` 只负责传输任务和保存结果。是否派发、选择哪个 backend，以及最终结论，遵守当前全局与项目 `AGENTS.md`、相关 `agent-docs/handoff.md` 和用户要求；不要在本 Skill 中维护 backend 型号或路由表。

- 用户明确指定 backend、模型或 `--pro` 时，必须原样使用，不得替换或降级。目标不可用时先报告；只有用户允许替代时才能改派。
- Prompt 会发送给外部模型，且 backend 可能获得工作目录写入权限。不得写入密钥；必须明确目标、工作目录、范围、约束、验收标准和验证方式。
- 真实能力以 `~/.handoff/config.yaml` 与 `handoff run --dry-run` 为准。Dry-run 不证明远端认证可用；未经明确要求，不要为探活发起付费调用。

## 新任务协议

1. 原子创建 prompt 文件并保存命令返回的路径，不得自行拼文件名：

   ```bash
   handoff new --backend <backend> --slug <slug> --write <<'__HF_EOF__'
   [完整任务、工作目录、范围、约束、验收与验证方式]
   __HF_EOF__
   ```

2. 启动零上下文 `handoff-runner`，只发送元数据，不发送 prompt 正文：

   ```text
   BACKEND=<backend>
   PROMPT_FILE=~/.handoff/tasks/<run-id>.prompt.md
   CWD=<working-directory>
   PRO=1                  # 仅用户要求或路由规则明确要求时
   RESUME_RUN_ID=<first-run-id>  # 仅续接时
   ```

3. 对 runner 使用一次与任务规模匹配的长时间等待。主会话不得启动 handoff 后轮询 shell、结果文件或日志。
4. runner 返回 `RESULT=<path>` 后，读取 `.result.md`，检查实际文件、测试或其他产物，再由主会话给出结论。只有 runner 失败、RESULT 无效或结果缺失时，才读取少量 `.out.txt` 诊断。

## 续接

仅在同一任务、同一 backend、同一工作目录且首次 RUN_ID 明确时续接。为增量指令重新执行 `handoff new --write`，再按上述 runner 协议传入 `RESUME_RUN_ID=<first-run-id>`。不得跨 backend、工作目录或无关任务续接；存在多个候选 RUN_ID 时先询问。

向用户展示 home 下路径时缩写为 `~/.handoff/...`。
