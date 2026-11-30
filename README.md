# AI Dev Team

A lightweight, local-first multi-agent software development orchestrator for macOS Apple Silicon.
Cloud model APIs only; no local LLMs. Version 0.7.0 implements P0 to P7 (see
`docs/IMPLEMENTATION_PLAN.md`). Real model and real OpenCode runs still have to be checked
on your Mac. The tests use a fake OpenCode binary and a fake review verdict.

## Desktop app (macOS, Windows, Linux)

Download the build for your system from the repo's Releases (or a pull request's
Actions artifacts). Python is included; you only need OpenCode and git installed.

- macOS: open the `.dmg`, drag AI Dev Team to Applications. It is not signed yet, so
  the first time right-click it and choose Open.
- Windows: unzip, run `AI Dev Team.exe` (SmartScreen: More info, Run anyway).
- Linux: untar, run `ai-dev-team/ai-dev-team`.

On macOS one script does the whole thing: it creates the venv, installs the dependencies,
runs PyInstaller, builds the dmg, self-checks the packaged app and prints where the result is.

```bash
./packaging/desktop/build_dmg.sh            # -> dist/AI-Dev-Team-<ver>-macos-<arch>.dmg
./packaging/desktop/build_dmg.sh --no-smoke # skip the self-check
./packaging/desktop/build_dmg.sh --fresh    # recreate .venv from scratch
```

You need Python 3.12+ and nothing else; the dmg is self-contained and runs on another Mac
without Python. PyInstaller cannot cross-compile, so build on the architecture you target.
CI (`.github/workflows/desktop.yml`) runs this same script on every push; a `v*` tag also
publishes the dmg to a Release.
On Windows or Linux, or to build without the wrapper script:
`pip install -e '.[package]'` then `python packaging/desktop/build.py --smoke`.
Publish all three: push a tag like `v0.7.0`.

## How it works

![AI Dev Team workflow](docs/images/ai-dev-team-flow.png)

LangGraph only runs the planning loop (Manager → Architect → validation, back to the
Architect when the task graph is rejected). After that, SQLite is the shared state: the
scheduler marks tasks READY, idle Developers claim them, the test gate and the Reviewer
decide PASS / REWORK / BLOCKED. The Reviewer first runs deterministic preflight rules
(including the contract check), then the Reviewer model sees only work that passed them.
When every task is done, final acceptance runs: the
program checks first, then the Manager, then you. You merge into main yourself.

## Requirement contract

Before the Manager runs, explicit repo paths, function names and commands in the request
are extracted into an immutable contract (for example `textstats/report.py` and
`to_json`). The Manager and Architect may add detail, but they cannot rename or relocate
those paths, rename the symbols, or drop the acceptance command. Plans that do are
rejected and sent back to the Architect. If a requested package path conflicts with an
existing module (such as `textstats.py` blocking `textstats/`), the plan is rejected
instead of silently writing `textstats.py`. Planning and the Developer prompt also list
functions that already exist in the requested files, so a task adds missing functions
instead of reimplementing working ones. Before any plan is saved, a deterministic
repository audit rejects tasks that ask to implement or create an existing function.
Verification-only tasks (`Verify`, `Check`, `Run tests`) are separate from Developer
tasks: the scheduler runs the contract check and the project's test commands directly,
records the reports, and completes the task without an empty diff, a model call, or a
merge. Immediately before a Developer starts, the scheduler rechecks additive tasks
against their worktree; if every required function already exists, it blocks the stale
task instead of spending a model call and failing the same contract check again. Fixes
and other non-additive tasks are never blocked by that check.

After the test gate, the Reviewer's deterministic preflight checks that every owned file
exists, every required Python symbol is importable and callable, and the diff touches no
files outside the task. If the request says not to change existing functions, it also
compares every existing Python function with the diff base and rejects edits to it. A
failed preflight sends the task to REWORK without calling the Reviewer model. The same
contract is re-checked on the integration branch during final acceptance. A task with an
explicit contract cannot be marked COMPLETED unless its latest contract report passed.
The same gate rejects tests that import a bare root module shadowing a requested package
(for example `from report import to_` when the contract requires
`textstats.report.to_json`); tests must exercise the contract module, not a same-named
file at the repository root.

## Roles

| Agent | Default model (OpenRouter free) | Job |
|---|---|---|
| Manager | Nemotron 3 Ultra `:free` | turns a request into a plan |
| Architect | Nemotron 3 Ultra `:free` | builds a dependency-checked task DAG |
| Developer A/B | Nemotron 3.5 Super `:free` through OpenCode | write code, one worktree per task |
| Reviewer | Gemma 4 31B `:free`, separate process | deterministic preflight first, then reads the diff and test report; has a veto |
| Scheduler | (code, no model) | leases, retries, state machine, merge queue |

The default is `config/agents.yaml` = the `openrouter-free` preset: one `OPENROUTER_API_KEY`,
no cost, but rate-limited (concurrency 1). For stronger paid models run
`ai-dev-team use-preset openrouter`; free in mainland China: `ai-dev-team use-preset zhipu-free`
(see 智谱免费预设 below); any other vendor (DeepSeek, DashScope, ...) is set up by
hand on the model settings page.

## Install

```bash
cd ~/code/ai-dev-team
python3.12 -m venv .venv && source .venv/bin/activate
pip install -U pip && pip install -e '.[dev]'
pytest                      # 66 passed
```

## Mac app (one page for everything)

```bash
./packaging/desktop/build_dmg.sh             # -> dist/AI-Dev-Team-0.7.0-macos-arm64.dmg
```

That one command builds the self-contained app: venv, dependencies, PyInstaller, dmg,
self-check. Open the dmg, drag AI Dev Team to Applications, double-click.

Or build an app that uses a venv kept outside the bundle (smaller, for your own Mac):

```bash
./packaging/macos/build_app.sh --install     # then double-click "AI Dev Team"
```

The app opens one local page with three tabs: **项目与运行** (add a project, plan, run, merge,
live logs, stop), **看板** and **模型设置**. See `docs/MAC_APP.md` for details. The app can't go
on the Mac App Store because the sandbox forbids running git, OpenCode and swift on your repos.
Use `--sign` on `build_app.sh` for Developer ID distribution.

## Set up models and keys

```bash
ai-dev-team ui              # http://127.0.0.1:8765/?token=...  settings + /dashboard
```

On that page, set each agent's model, fallbacks and reasoning level. Paste each API key there:
it is stored in `~/.ai-dev-team/secrets.env` with mode 600, and environment variables take
priority over it. Press **测试** to make one real call per model. Saving runs the same checks
as the CLI: the Manager and the Reviewer can't use the same model, and the Reviewer never
falls back to the Manager's model.

```bash
ai-dev-team init            # create/upgrade the DB, register agents
ai-dev-team config-check    # keys + OpenCode present? (calls no model)
ai-dev-team opencode-check  # OpenCode version, supported flags, model ids it knows
```

If OpenCode spells a model differently (`opencode models`), map it under **OpenCode → 模型名映射**
in the page, or under `opencode.model_map` in `config/agents.yaml`.

### 智谱免费预设（zhipu-free，国内直连）

智谱 BigModel 的 GLM-4.7-Flash 免费（200K 上下文，只限并发）。这个预设让 Manager、Architect、
Developer 都用 `zhipuai/glm-4.7-flash`；Reviewer 用另一个免费模型 `zhipuai/glm-4.6v-flash`
（规则不允许 Manager 和 Reviewer 用同一个模型），备用 `zhipuai/glm-4-flash-250414`。并发 1。
默认预设仍是 openrouter-free，不会自动切换。

1. 在 https://bigmodel.cn/usercenter/proj-mgmt/apikeys 创建 API Key。
2. 切换预设（旧配置自动备份为 `.bak`）：
   ```bash
   # 桌面 App 的配置
   AI_DEV_TEAM_CONFIG="$HOME/Library/Application Support/AI Dev Team/agents.yaml" \
     ai-dev-team use-preset zhipu-free
   # 或者源码目录里的 config/agents.yaml
   ai-dev-team use-preset zhipu-free
   ```
   没有命令行时也可以直接复制：`cp config/agents.zhipu-free.yaml "$HOME/Library/Application Support/AI Dev Team/agents.yaml"`（先自己备份原文件）。
3. 打开 App →「模型设置」→ 页面底部厂商表里 `zhipuai` 一行（`ZHIPU_API_KEY`）→ 粘贴 Key →「保存 Key」。
   然后在任一角色上按「测试」。
4. OpenCode：模型 id `zhipuai/glm-4.7-flash` 就是 OpenCode 自己的厂商 id（models.dev 的
   `zhipuai` = open.bigmodel.cn），不用填模型名映射。App 运行 Developer 时会把 `ZHIPU_API_KEY`
   传给 OpenCode，一般不用再登录。想在终端里单独用 OpenCode，或 `opencode models` 里看不到它时：
   `opencode auth login` → 选 **Zhipu AI**（不要选 Z.AI，那是国际站 api.z.ai）→ 粘贴同一个 Key。
5. 检查：`ai-dev-team config-check`（缺 Key 会用中文提示），`ai-dev-team opencode-check`
   （应显示 `zhipuai/glm-4.7-flash -> zhipuai/glm-4.7-flash: ok`）。

注意：免费模型并发很低，限流（429）会自动等待重试；GLM-4.7 默认开启深度思考，单次调用较慢
（超时设为 300 秒）。

## The target repo (MiniTot)

Commit an `.ai-dev-team.yaml` at the root of MiniTot. For a Swift Package:

```yaml
test_commands:
  - swift test
test_timeout_s: 1200
```

## Run

```bash
ai-dev-team project-add minitot ~/code/MiniTot
ai-dev-team plan minitot "给 MiniTot 增加 ..." --no-save   # preview Manager + Architect output
ai-dev-team plan minitot "给 MiniTot 增加 ..."             # save the task DAG
ai-dev-team run minitot --dry-run                         # scheduling only, no code touched
ai-dev-team run minitot --opencode                        # the real thing
ai-dev-team tasks minitot ; ai-dev-team events <task>
ai-dev-team integration minitot                           # what is ready for you to merge
```

### What `run --opencode` does with each task

1. Creates the worktree `~/.ai-dev-team/worktrees/minitot/<task>` on branch `aidt/minitot/<task>`.
   The branch starts from `aidt/minitot/integration`, so it already contains the finished
   tasks it depends on.
2. Runs `opencode run --model ... --standalone --auto --archived "<prompt>"` with the worktree
   as its working directory. Two Developers run in parallel at most. On timeout, the whole
   process group is killed.
3. Test gate: runs `swift test` in that worktree. API keys are removed from the test environment.
4. Reviewer preflight runs deterministic hard rules first, including the contract check.
   Only work that passes reaches the Reviewer model, which runs in a separate process and
   reads only the task, acceptance criteria, earlier fixes, the diff and the test report.
   Hard rules can turn its PASS into REWORK. REWORK sends the task back with concrete
   fixes. After 3 reworks the task is BLOCKED and the Manager is asked to re-plan.
5. Merge queue, one task at a time, into `aidt/minitot/integration` with `--no-ff`. If the
   merge conflicts, the task goes back to the Developer with the conflict markers in its
   worktree. Then `swift test` runs on integration. If it fails, the merge is undone and the
   task goes back for rework. Only after both pass is the task marked COMPLETED and its
   worktree removed.
6. **`main` is never checked out, committed, reset or merged into.** You review
   `aidt/minitot/integration` and merge it yourself:
   `git -C ~/code/MiniTot merge --no-ff aidt/minitot/integration`.

### After a crash or Ctrl+C

`ai-dev-team run ... --opencode` picks up where it stopped. Expired leases go back to READY.
Tasks left in TESTING, REVIEWING or MERGE_QUEUED are finished without redoing the
Developer's work. A merge left half done on integration is aborted first. A worktree
that was deleted or broken is rebuilt from its branch. To do these steps by hand:
`ai-dev-team recover` (leases), `ai-dev-team review <task>` and `ai-dev-team merge <project>`.

右上角的“显示”可以在**跟随系统 / 浅色 / 深色**之间切换，选择会保存在本机并同步到
看板和模型设置页；系统模式会跟随 macOS 的外观变化。

配置里的 `developer_routing.simple` / `.complex` 会按任务复杂度覆盖 Developer 主模型；
设置页会说明，看板显示实际使用的模型。App 的“开发”卡片同时显示有效并发
（`min(max_concurrency, Developer 数量)`）。验收命令只允许白名单内的测试/构建/只读工具，
验收卡片会列出将执行的完整命令。

历史数据默认保留 30 天：`AI_DEV_TEAM_CALL_RETENTION_DAYS` 控制模型调用正文，
`AI_DEV_TEAM_HISTORY_RETENTION_DAYS` 控制 `events` / `model_usage`；也可运行
`ai-dev-team prune-calls --days N` 和 `ai-dev-team prune-history --days N`（0 表示不清理），
或在「模型设置 → 历史数据」里点“清理历史”。导出调用记录用
`ai-dev-team export-calls calls.jsonl --project <id> [--full-text]`：默认只写摘要，
`--full-text` 才会读取 `~/.ai-dev-team/call-text/` 里的完整正文，疑似 Key 默认打码。
界面文案集中在 `src/ai_dev_team/i18n.js`（`AIDT.label(kind, key)`），三个页面共用同一份术语。
失败的操作会带错误码（`TRANSIENT` /
`CONFIG` / `ENVIRONMENT` / `STATE` / `PROGRAMMING` / `CRASH`）显示在日志标题和“最近错误”
卡片；`PROGRAMMING` 会直接阻塞该任务，不消耗返工次数。

看板的历史运行记录保存在 SQLite 中（`runs` / `run_tasks`），重启 App 后仍可切换查看；
每次运行包含哪些任务是显式记录的，不再依赖 `updated_at` 时间窗口推断。看板支持表格/卡片
两种视图，窄屏自动使用卡片；模型调用的大段正文放在 `~/.ai-dev-team/call-text/`，默认保留
30 天（`AI_DEV_TEAM_CALL_RETENTION_DAYS=0` 表示永久保留，`ai-dev-team prune-calls --days N`
可手动清理）。前端冒烟测试：先 `uv run playwright install chromium`（或使用本机 Chrome），
再运行 `uv run pytest tests/test_ui_smoke.py`。

## Final acceptance

Each completion criterion in the plan has a check: a command (exit code 0 means met) or a
manual step for you. UI criteria work as commands when they are UI tests (Playwright for
web, `xcodebuild test` with XCUITest for iOS); looks and wording stay manual. Tests can save
screenshots under `.ai-dev-team/acceptance/` (or `acceptance_artifacts:` in
`.ai-dev-team.yaml`) and the app shows them.

```bash
ai-dev-team acceptance minitot                         # program checks + Manager review
ai-dev-team accept minitot                             # you accept (--force if there are gaps)
ai-dev-team reject minitot --note "按钮太小" --replan   # note becomes the next plan
```

The Manager can only mark a criterion met with evidence; command criteria are decided by
the exit code and manual ones always go to you. If the integration branch changes after
the check, it has to run again. Plans made before this version have no saved plan: plan
again to use acceptance.

## Other commands

`review <task>` re-runs the test gate and the Reviewer, which also retries a review that
errored. `test-check --workspace DIR` runs the tests only. `agents` shows the configured
agents. `status` shows a summary.

## Notes for an 8 GB Mac

- The first `swift test` in each new worktree builds from scratch. Keep `test_timeout_s` generous.
- `defaults.max_concurrency: 2` is the ceiling. Use 1 if builds swap.
