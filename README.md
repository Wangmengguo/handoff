<div align="center">
<img src="https://raw.githubusercontent.com/dazuiba/handoff/main/docs/assets/handoff-hero.jpg" width="100%" alt="hero">

# With **Handoff**, your coding agents can finally work together.


| You're in | Hand off to | Why |
| :-- | :-- | :-- |
| Claude Code / Codex | **DeepSeek** | It does the simple work fast and cheap; save the expensive quota for decisions |
| DeepSeek | **Codex / Opus** | Borrow a brain for hard problems, bring the answer back to your session |

No tool-switching, no lost context.

**English** · [简体中文](README.zh-CN.md)

</div>

## Why handoff

If you use more than one coding agent, these will sound familiar:

- 💸 **"Claude / Codex: the $20 plan never lasts. The $100 plan costs too much."**<br>
  — Just say: *"Use handoff to give this task to DeepSeek."* DeepSeek does the work fast and cheap. Save your expensive quota for decisions.
- 🤔 **"DeepSeek is stuck. I want a second opinion from Codex."**<br>
  — Just say: *"Use handoff to ask Codex what it thinks."* No new terminal. No re-explaining. The answer comes back to your current session.
- 🔁 **"The handoff task finished. Now I have a follow-up."**<br>
  — Just say: *"Resume the last DeepSeek handoff session, then do X."* It sends one more message in the old conversation, preserving its context.


**The routing is simple:** use `go-deepseek` through Pi and your OpenCode Go login by default, or configure the official DeepSeek API as an independent alternative. Reserve premium subscriptions for planning and review.

| Option | Relative cost for the same work |
| --- | --- |
| Claude Sonnet (subscription) | 1× (baseline) |
| DeepSeek official API | **1/3** |

So: **only pay for the SOTA model** (Opus / GPT-5.5) when its judgment matters; routine execution can go to either DeepSeek route.

## Quick start

> **Before you start:** handoff works inside Claude Code (CLI or desktop app), Codex, or Pi. The default `go-deepseek` backend requires Pi with an active OpenCode Go login; without Pi, select another configured backend explicitly.

### 1. Install

```bash
uv tool install handoff-cli
handoff init        # creates config and installs the generic skills/runner
uv tool upgrade handoff-cli   # update to the latest version
```

### 2. Choose your DeepSeek route

The default `go-deepseek` backend reuses Pi's OpenCode Go login and needs no extra token. The `opus` and `codex` backends likewise reuse your local Claude Code / Codex logins. If you prefer the official DeepSeek API, set `DEEPSEEK_API_KEY` in your environment or `~/.handoff/.env`.

```yaml
# ~/.handoff/config.yaml — handoff init generates this for you
backends:
  go-deepseek:                       # ← first = default
    type: pi
    model: opencode-go/deepseek-v4.1-flash

  deepseek:                          # optional official API route
    type: claude
    model: deepseek-flash
    pro_model: deepseek-flash
    env:
      ANTHROPIC_BASE_URL: https://api.deepseek.com/anthropic
      ANTHROPIC_AUTH_TOKEN: "${DEEPSEEK_API_KEY}"
      ANTHROPIC_MODEL: "{model}"

  opus:                              # local claude login — zero config
    type: claude
    ...
  codex:                             # local codex login — zero config
    type: codex
    ...
```

### 3. Dispatch your first task

Go back to Claude Code and say:

> Make a plan, then use handoff to give it to DeepSeek.

Claude Code runs the task in the background; Codex delegates waiting to its managed runner; Pi waits in a foreground bash call. In every host, the agent reads and verifies the result before reporting back.

### 4. Who you can hand work off to

Claude Code, Codex, and Pi each install one generic `handoff` skill. Name the desired
target directly, such as “use handoff with DeepSeek”, “use the codex backend for
a second opinion”, or “handoff to Opus”. An explicit backend, model, or pro tier
is binding; autonomous fallback is allowed only when no target was specified or
the user explicitly permits it.

### 5. Watch progress / browse history

In Claude Code, expand the background shell to see live progress without adding it to the main session's context. Codex waits through its managed runner, while Pi keeps the foreground bash call open until handoff exits. On any host, use `handoff list` and `handoff tail` to browse history or follow a task separately (see the FAQ below).

## FAQ

<details>
<summary><b>How do I browse the task list or watch a task's progress?</b></summary>

<br>

Dispatching and resuming are the AI's job (`handoff run` / `handoff resume` under the hood). These two commands are for you — browse the list, watch the progress:

<table>
<tr>
<td width="50%" valign="top">

**`handoff list` / `handoff ls`** — interactive TUI over your full task history. See the full prompt, live status, and final result; press `O` on a row to reload that conversation and keep chatting.

</td>
<td width="50%" valign="top">

**`handoff tail <run-id>`** — follow a task's output stream live, like looking over its shoulder.

</td>
</tr>
<tr>
<td valign="top">

<!-- docs/assets/list-tui.jpg — ~480px wide — TUI list + detail view, highlight G/C shortcuts -->
<img src="https://raw.githubusercontent.com/dazuiba/handoff/main/docs/assets/list-tui.jpg" width="100%" alt="handoff list interactive TUI">

</td>
<td valign="top">

<!-- docs/assets/tail.jpg — ~480px wide — handoff tail live stream -->
<img src="https://raw.githubusercontent.com/dazuiba/handoff/main/docs/assets/tail.jpg" width="100%" alt="handoff tail live follow">

</td>
</tr>
</table>

</details>

<details>
<summary><b>Can I change the TUI theme?</b></summary>

<br>

Yes. Inside `handoff list` and `handoff tail`, press `D` to toggle between `textual-dark` and `textual-light`. Your choice is saved automatically to `~/.handoff/tui_state.json` and restored next time you run the TUI.

</details>

<details>
<summary><b>Can I dispatch several tasks at once?</b></summary>

<br>

Yes, subject to the host's execution model. Claude Code can launch several background tasks, while Codex can use one managed runner per task and wait for them independently. Pi waits in the foreground for each handoff call and has no managed background completion notification, so parallel dispatch depends on Pi's own agent or tool concurrency.

<!-- docs/assets/parallel.jpg: ~621px wide; 2-3 concurrent tasks from one message, each with its own RESULT= path -->
<img src="https://raw.githubusercontent.com/dazuiba/handoff/main/docs/assets/parallel.jpg" width="621" alt="Parallel dispatch">

</details>

<details>
<summary><b>No uv / installing from source?</b></summary>

<br>

`pipx install handoff-cli` or `pip install handoff-cli` work just as well. From source:

```bash
git clone https://github.com/dazuiba/handoff && cd handoff
uv tool install -e .
handoff init
```

</details>

<details>
<summary><b>How do I add a custom backend / what goes in the env block?</b></summary>

<br>

Add one more entry under `backends` — any Anthropic-compatible endpoint works:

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

The env block is entirely yours — every key=value you set is exported before the CLI launches. `{model}` substitutes the resolved model name, `${ENV_VAR}` expands from your shell. Run `handoff env` to see where everything lives. Full details: **[configuration docs (Chinese) →](docs/configuration.zh-CN.md)**.

</details>

<details>
<summary><b>How does it actually work?</b></summary>

<br>

1. Your agent writes the complete task to a prompt file. handoff launches the matching CLI (`claude -p` / `codex exec`) in an isolated context and streams the full output to disk.
2. The host controls how the task is awaited:
   - Claude Code runs handoff as a background command and receives a completion notification.
   - Codex delegates one foreground handoff command to a managed, zero-context `handoff-runner`; the main session waits for the runner instead of polling handoff itself.
   - Pi runs handoff in a foreground bash call. Pi currently has no managed background completion notification, so that call remains occupied until handoff exits or times out.
3. When handoff exits, the waiting shell or runner returns one line: `RESULT=<path-to-result-file>`.
4. The agent reads the result file, verifies the actual artifacts, and reports back to you.
5. The `RESULT=` path is also a stable handle for the conversation: every follow-up round resumes the same session.

</details>

**More docs**

- **[CLI reference (Chinese) →](docs/cli-reference.zh-CN.md)** — full usage of `run` / `resume` / `list` / `tail` / `env` / `init`, run-id encoding, on-disk file layout.
- **[Configuration (Chinese) →](docs/configuration.zh-CN.md)** — mechanism vs data layers, env block, `${ENV}` interpolation, include, custom backends.
- **[Design notes (Chinese) →](docs/design.zh-CN.md)** — skill installation, execution strategy, and the RESULT= protocol.
- **[Remote MCP & multi-account guide (Chinese) →](docs/handoff-remote.zh-CN.md)** — StreamableHTTP + OAuth 2.0 gateway for Gemini Web / Task orchestration and switching Google accounts seamlessly.
