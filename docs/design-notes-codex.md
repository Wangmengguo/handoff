# Codex 流解析笔记

[← 返回 README](../README.zh-CN.md)

本文档记录 `codex exec --json` 输出流的事件语义，以及 `cli/stream.py` 中
`CodexStreamParser` 如何将其映射为 handoff 的通用 display 事件。内容直接来自
当前实现，不作为 codex-cli 的正式协议承诺——codex 仍把 `--json` 标记为
experimental，handoff 以「跳过未知事件」的方式容忍 schema drift。

## 解析器输入

`codex exec --json` 在 stdout 逐行打印 JSON 事件（每行一个完整 JSON 对象）。
`CodexStreamParser.feed(line)` 对每一行做如下处理：

1. 去除首尾空白，若不以 `{` 起始则直接跳过（非 JSON 行）。
2. `json.loads` 解析；解析失败或结果不是 `dict` 则跳过该行。
3. 读取 `obj["type"]` 作为事件类型，并取当前时间戳 `_now_ts()` 用于进度行
   （codex 事件本身不提供稳定时间戳，handoff 用本地时间戳补足）。

`finish()` 返回空列表——codex 的终态完全由 `turn.completed` / `turn.failed`
事件显式驱动，不存在待 flush 的尾部挂起（与 `ClaudeStreamParser` 的
pending/dedupe 机制不同）。

## display 事件契约

`feed` / `finish` 返回 `list[tuple[str, str]]`，元组首元素固定为以下之一：

| 事件 | 含义 | 由谁消费 |
| --- | --- | --- |
| `("progress", text)` | 带 `HH:MM:SS` 前缀的进度行 | `execute_run` 写入 stderr + `.out.txt` |
| `("session", id)` | backend 报告的真实 session id | `execute_run` 持久化到 `runs.session_id`，保证可续接 |

终态结果不通过事件返回，而是写入解析器实例字段：
`result_text`（最终正文）与 `result_is_error`（是否出错），由 `execute_run`
在流结束后读取。

## 事件分发表

下表对应 `CodexStreamParser.feed` 中的分支，逐一说明触发条件与产出。

### `thread.started`

- 取 `obj["thread_id"]`。
- 若存在：设置 `self.session_id`，产出 `("session", tid)` 与
  `("progress", f"{ts} session {tid}")`。
- 作用：codex 给出该线程的稳定 `thread_id`，handoff 用它做 session 续接句柄
  （`codex exec resume` 返回相同 thread_id，因此句柄天然稳定）。

### `item.started` 与 `item.completed`

事件体在 `obj["item"]`（`dict`）。按 `item["type"]` 分发：

| `item.type` | 触发事件 | 产出 |
| --- | --- | --- |
| `command_execution` | 仅 `item.started` | `("progress", f"{ts} $ {command}")`，`command` 来自 `item["command"]`，经 `_first_line` 截断到 200 字符；为空则不产出 |
| `reasoning` | 仅 `item.completed` | `("progress", f"{ts} {text}")`，`text` 来自 `item["text"]`；空则不产出 |
| `agent_message` | 仅 `item.completed` | 记录到 `self._last_agent_message`（用于终态），同时产出 `("progress", f"{ts} {text}")`；空则不产出 |

其余 `item.type` 或事件类型不匹配（如 `item.started` 的 `reasoning`）一律跳过。

### `turn.completed`

- 若 `self._last_agent_message is not None`：设 `result_text = _last_agent_message`、
  `result_is_error = False`。
- 即「本回合最后一个 `agent_message` 作为最终结果正文」。如果整轮没有任何
  `agent_message`，则 `result_text` 保持 `None`，由 `execute_run` 走失败路径。

### `turn.failed`

- 取 `obj["error"]["message"]`，缺失时回退字符串 `"turn failed"`。
- 设 `result_text = message`、`result_is_error = True`。
- 产出 `("progress", f"{ts} error: {message}")`（经 `_first_line` 截断）。

### `error`

- 视为瞬时错误（如重连重试），仅产出进度行 `("progress", f"{ts} error: {message}")`，
  继续流式解析，不改变终态。
- `message` 来自 `obj["message"]`，为空则不产出。

### 其余 `type`

未列出的事件类型一律跳过——这正是容忍 schema drift 的关键：codex 新增事件
不会让 handoff 崩溃或误判结果。

## 容错原则

- **未知事件/类型跳过**：所有未在上方分支命中的对象直接忽略。
- **字段缺失跳过**：`thread_id` / `command` / `text` 等为空或缺失时不产出进度
  行，但也不报错。
- **JSON 解析失败跳过**：单行损坏不会中断整个流。
- **缩写展示**：所有进入进度行的字符串经 `_first_line` 取首行并截断到 200 字符，
  避免多行文本撑爆 `.out.txt`。

## 终态判定（由 `execute_run` 负责）

`feed` 循环结束后，`execute_run` 读取 `parser.result_text` / `result_is_error`：

- `result_text is not None and not result_is_error` → 调用 `finish_success`
  写入 `.result.md`，状态置 `success`，退出码 0。
- 否则 → 状态置 `error`，写入诊断信息（含 JSONL 路径与 backend 报错），
  退出码 1。

注意 codex 路径**不走** `extract_result(jsonl_path)` 兜底——该兜底仅适用于
claude backend。codex 完全依赖上述显式 `turn.*` 事件。