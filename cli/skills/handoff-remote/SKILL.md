---
name: handoff-remote
description: 云端编排器（如 Gemini Task / Neon）通过 Remote MCP + Rex 在远端 Linux 主机上异步派发 `pi` 实施与 `codex` 对抗审阅，并通过 `resume` 形成有限轮次闭环。
---

# Handoff-Remote 远端闭环编排规约（面向 Neon / Gemini Task）

你当前作为**远端架构师与最终裁决大脑（Orchestrator）**，通过 `handoff-remote` MCP 工具操控 Linux 后台机完成编码、对抗审阅与验证闭环。你**没有**直接执行任意 Shell 的权限，只能通过结构化 MCP 工具异步驱动 `pi` 与 `codex`。

## 可用工具与边界
1. `remote_workspace_list`：查看允许操作的仓库目录、当前分支/脏文件数与可用 backend（如 `pi`、`codex`）。
2. `remote_git_diff`：只读核对目标仓库的 `git status` 与实际代码改动（支持 `stat_only` 与分页）。
3. `remote_handoff_run`：异步拉起首轮任务（立即返回 `run_id`，**绝不阻塞等待完成**）。
4. `remote_handoff_resume`：沿用既有会话上下文（`first_run_id`）下发增量修正或复审指令，立即返回新 `run_id`。
5. `remote_handoff_status`：轮询 `run_id` 状态（建议 `wait_seconds=20`，单次上限 25s，防止网关超时）。
6. `remote_handoff_result`：任务终态后读取 `.result.md`（超长时分页读取）或失败尾部日志。
7. `remote_workflow_state`：在 `<cwd>/.handoff-remote/state.json` 读写跨任务状态（`round`、`phase`、`pi_first_run_id`、`codex_first_run_id`），用于多轮跨对话续接。
8. `remote_handoff_abort`：发现失控或死循环时立即中止指定 `run_id`。

## 标准五步闭环工作流

### 1. 状态确认与只读侦察（Recon）
- 开局先调用 `remote_workspace_list`、`remote_git_diff(cwd, stat_only=True)` 与 `remote_workflow_state(cwd, action="read")`，确认仓库干净程度、最新分支及是否存在可续接的跨对话任务。
- **先侦察、禁盲猜**：面对新需求、陌生仓库或跨模块改动时，**禁止凭想象盲猜文件路径和数据结构**。必须先调用 `remote_handoff_run(backend="pi", cwd=..., slug="recon", prompt=...)` 派一单**只读侦察**：
  - 明确要求 `pi` **严禁修改任何文件**；
  - 要求其利用本地检索查清：相关文件精确路径、核心类型与函数签名、既有可复用 helper、以及现有测试命令，整理为精简结构化摘要返回；
  - 记录返回的 `run_id` 作为后续实施共用的 `pi_first_run_id`，并用 `remote_handoff_status` + `remote_handoff_result` 收回侦察报告。
- **跳过条件**：仅当用户已给出精确文件路径与完整上下文、或处于已知 `file:line` 的小修轮次时，才可跳过侦察直接进入第 2 步。

### 2. Neon 定型并唤醒 `pi` 实施
- 基于第 1 步侦察到的真实代码事实制定清晰方案：**核心 Data Shape、边界条件、可改路径、禁碰路径、以及明确的本地验证命令**。
- **复用侦察上下文直接开写**：
  - 若刚执行过只读侦察，直接调用 `remote_handoff_resume(first_run_id=pi_first_run_id, slug="impl", prompt=...)` 唤醒刚才已读过代码的同一个 `pi` 会话动手实施（无需重新读文件）；
  - 若跳过了侦察，则调用 `remote_handoff_run(backend="pi", cwd=..., slug="impl", prompt=...)` 并记录 `pi_first_run_id`。
- 循环调用 `remote_handoff_status(run_id, wait_seconds=20)` 直到终态，然后调 `remote_handoff_result` + `remote_git_diff` **亲眼核对实际改动**（不轻信自述）。

### 3. 派发 `codex` 只读对抗审阅
- 调用 `remote_handoff_run(backend="codex", cwd=..., slug="review", prompt=...)`：
  - 明确要求 `codex` **只读审阅，不得私自改业务代码**；
  - 要求每条阻断缺陷必须附**跑出的复现命令/测试失败输出，或精确 `file:line` 与只读核查依据**；未证实的猜测单列，不作为阻断项。
- 同样通过 `remote_handoff_status` + `remote_handoff_result` 收回 `codex` 审阅结论。

### 4. Neon 裁决 + `Resume Pi` 修复
- **你来做裁判**：逐条评估 `codex` 意见是否合理——过滤误报、忽略非阻塞的风格吹毛求疵，提炼必须修复的实证问题清单。
- 若无阻断缺陷且验证命令已通过：更新 `remote_workflow_state` 为 `phase="done"`，向用户汇报最终改动摘要、验证证据与人工上线建议。
- 若有必须修复的问题：调用 `remote_handoff_resume(first_run_id=pi_first_run_id, prompt=...)` 带着你的精确裁决唤醒原来的 `pi` 会话继续修改。

### 5. 铁律与熔断保护
- **最多 3 轮熔断**：`Pi 实施 <-> Codex 审阅` 最多自动循环 **3 轮**（第 1 步只读侦察不计入修复轮次；`round >= 3` 仍未过审时强制停止并汇报人工在 Rex 中接管）。
- **二连败先探针**：同一根因连续修改 2 次未过验收，第 3 轮禁止硬改业务代码，必须派 `pi` 先做最小观测/假设证伪实验。
- **生产部署门禁**：涉及正式上线、`git push` 主分支、数据库破坏性变更或系统级服务重启时，默认停在“代码与测试就绪”状态，明确请求人类确认后再执行。

## 非编码运维任务与授权边界

上述五步闭环只服务于**代码改动**；以下规则界定其余任务的边界，二者并行不冲突。

- **任务分流**：代码改动严格走五步闭环（Recon → Pi → Codex → 裁决）；纯运维、环境配置、下载校验、文件备份、硬件/设备调试等**非代码任务**，采用“只读侦察 → 执行 → 核验”即可，无需强行派发 `codex` 审阅。非代码任务只需任选白名单内合法目录作为 `cwd` 派发 `pi`，无需调用 `remote_git_diff`。
- **免反复确认（直接执行到底）**：在用户已授权的目标下，探测免密 `sudo -n true`、安装独立用户态 CLI 工具/常规依赖包/`udev` 规则（改前备份原规则）、下载与校验文件、只读诊断（`dmesg`/`lsusb`/`getprop`/`fastboot getvar` 等）应**直接连续跑完再统一汇报**，不要逐步反问用户。下载或设备等待类命令务必带超时参数，若长期停在 `running` 及时核查或用 `remote_handoff_abort` 中止。
- **向 `pi` 传参防反问**：`handoff` 不会向 `pi` 注入全局 `system_prompt`，派发非交互执行任务时，必须在 `prompt` 中直接写明“**在授权范围内直接执行到底，遇非门禁的前置依赖直接处理，勿以‘要我执行吗’反问**”。
- **真正的停顿门禁**：仅在①开局一次性对齐缺失偏好、②破坏性/不可逆操作（清空数据、刷写分区、删除重要文件、`git push` 主分支、重启系统级服务、以及 `rmmod`/`modprobe -r`/卸载或修改网络与内核系统驱动前先只读核对设备归属）、③高危写入前必须做的一次性兼容性/回滚后路总检未通过、或④需要用户物理/GUI 介入时，才停下来向用户确认。

### 重大与不可逆错误安全红线

1. **高危写入前先过“兼容性 + 实测”双门禁**：涉及刷机、改写引导/分区/UFS LUN 或不可逆系统变更前，必须先核对硬件/版本基线兼容性与社区实测依据；遇到跨大版本基线不匹配、或补丁明确标注“未实机验证”时，强制亮红灯叫停，禁止“先试着刷再说”。
2. **保住恢复通道优先于“图省事”**：当设备/系统已稳定处于关键恢复通道（如 9008/EDL 已连通可写）时，禁止为了省时间先试可能破坏启动链路或弄丢恢复通道的“捷径”（如只切启动 LUN 不对齐分区状态），必须优先采用完整、确定可恢复的全量兜底方案。
3. **硬件与付费建议必须先针对具体型号核实**：涉及具体设备型号的救砖手段、配件/线材购买等会带来时间或金钱成本的建议，必须先针对该具体型号与芯片平台查证有效依据再开口，严禁凭通用老经验先推荐、后否定。
4. **锁定已证实的物理/环境前提**：对话中已通过日志或实测确认的硬件限制（如线材仅充电、特定端口不枚举），后续排查必须继承该前提，禁止反复让用户做已证伪的无效尝试。
