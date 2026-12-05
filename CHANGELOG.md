# Changelog

## Unreleased

- `repository.py` is split into `store/` mixins behind the unchanged `TaskRepository`
  facade: `executions.py` (claims, leases, retries, recovery), `reviews.py` (review,
  rework, verification, artifacts), `views.py` (board snapshot, run windows, merge
  records) and `events.py` (audit log). 1067 → 383 lines; every existing import and the
  public surface stay the same.
- The three pages load CSS and JS as separate assets (`app.css`/`app.js`,
  `settings.css`/`settings.js`, `dashboard.css`/`dashboard.js`) served like `theme.js`
  and `i18n.js`; the HTML files now hold only markup (103/62/61 lines), so the frontend
  can be linted and diffed without touching Python. `app.js` no longer hides logic in a
  template string.
- `ai-dev-team export-calls <file|->` writes the model call log as JSON Lines, filtered
  by `--project/--task/--run/--days`; previews by default, `--full-text` includes the
  bodies from `~/.ai-dev-team/call-text/`, and key-shaped strings are masked unless
  `--no-redact`.
- UI wording now lives in one file (`i18n.js`, served like `theme.js`): statuses, roles,
  job states, call/review verdicts, acceptance and test-failure causes. The app, board
  and settings page read it through `AIDT.label(kind, key)` instead of keeping their own
  copies, so the same status reads the same everywhere.
- 模型设置 → 测试 now names the failure cause (缺少 Key / Key 无效 / 模型不存在 /
  限流 / 连不上 API Base) with a fix hint, next to latency and tokens. Each main-model row
  has a 推荐 button that applies the strongest free OpenRouter model matching that role's
  output needs (JSON for Manager/Architect/Reviewer, tool calls for Developer).
- The browser smoke test now checks the step gating: with no project ① is the only step,
  with a project but no saved plan ② is enabled and ③ offers no button, and once every
  task is COMPLETED ③ offers 开始 Manager 验收 (and ④ stays without a merge target until
  integration has commits).
- Errors now carry a code the page shows (`TRANSIENT`, `CONFIG`, `ENVIRONMENT`,
  `STATE`, `PROGRAMMING`, `CRASH`) with a one-line hint: a failed job's 日志 header and
  the 最近错误 card include it, and the run summary prints fatal ones. A programming
  error (TypeError/KeyError/AttributeError...) stops the task and BLOCKs it without
  spending retries; network/rate-limit and config failures keep the existing retry path.
- 验收: the acceptance card lists each command's exit code, duration and the failing
  output tail (the data was already stored, now it is visible without opening the report).
- 模型设置 → 历史数据: a 清理历史 button deletes old events, model usage and call bodies
  (`POST /api/prune`, same retention as the CLI and env vars).
- Logging: every entry point (CLI, desktop app, reviewer process, UI server) writes
  WARNING+ to stderr with the job run id as a correlation id;
  `AI_DEV_TEAM_LOG_JSON=1` switches to one JSON object per line and
  `AI_DEV_TEAM_LOG_LEVEL` sets the level. The app shows a 最近错误 card with recent
  server warnings/errors and failed jobs' last output lines (`GET /api/errors`).
- 看板: the table's first column is sticky while scrolling and long error/rework text
  expands in place instead of being cut at 300 characters.
- App dialogs (diff, quit) trap Tab focus and return focus to the opener on close; the
  diff body is keyboard-scrollable.
- 团队协作: a busy agent shows its task title, not only the task id.
- Contract checks cache `git show <base-sha>:<path>` (resolved ref cached for 10 s) and
  AST function bodies by content, so repeated checks of an unchanged worktree skip the
  subprocess/AST work; a moved base branch resolves to a new sha and misses the cache.
- Developer complexity routing now actually overrides the developer's main model when
  `simple` / `complex` is configured; the chosen model is written to the task and
  execution so the board shows what ran. The settings help text says so.
- The app shows effective concurrency (`min(config max_concurrency, developer count)`),
  and free presets are covered by a test that keeps that value at 1.
- State-machine table added in `docs/STATE_MACHINE.md`; illegal transitions now include
  the owning component's next step and the allowed targets.
- Acceptance command safety is now an allowlist (`python -m pytest`, package test/run,
  read-only git, known npx tools, etc.) instead of a blacklist; the acceptance card
  lists the exact commands before they run.
- Function scans used by plan audits/`obsolete_reason` are content-addressed cached, so
  repeated checks of an unchanged worktree skip the AST parse; a changed file or base
  SHA naturally misses the cache.
- `prune-history` / `AI_DEV_TEAM_HISTORY_RETENTION_DAYS` clean old `events` and
  `model_usage` rows (default 30 days, 0 keeps all).
- Process liveness is behind a `ProcessProbe`; if the platform probe is unavailable,
  recovery falls back to lease expiry and the UI reports the degraded mode.

- Display mode: shared `跟随系统 / 浅色 / 深色` selector in the app shell (and on the
  standalone board/settings pages), persisted in `localStorage` and synced to embedded
  pages. System mode follows OS changes live; an explicit light choice wins over a dark
  OS. All three pages now have a complete near-black palette, not just a media-query
  override on the board.

- Live updates: `GET /api/events/stream` streams new SQLite events over SSE (one
  tailer thread, `Last-Event-ID` replay, heartbeat, subscriber cap). The app and board
  refresh on a change; the existing polling stays as a fallback. No external assets.
- 看板: table/卡片 view toggle (persisted), responsive cards under 720 px, keyboard-
  focusable rows/cards, labelled status, a focus trap and focus return for the call
  dialog, and a dark colour-scheme variant.
- Large model-call bodies (>32k chars) are gzip files under `~/.ai-dev-team/call-text/`
  (mode 600); the row keeps a 2k-char preview. `prune-calls` and
  `AI_DEV_TEAM_CALL_RETENTION_DAYS` (default 30, 0 keeps all) delete old rows and files.
  Reviewer prompts and the acceptance Manager report included.
- `repository.py` is split into `store/` aggregates (runs, calls, plans) with
  `TaskRepository` as the facade; existing imports are unchanged.
- Playwright smoke test for the board (card view, mobile width, keyboard row selection);
  it uses installed Chrome and skips if unavailable.

- Correctness: completing an "already done" contract task now writes the
  `CONTRACT_REPORT` the completion guard requires (it used to be re-claimed forever);
  repository Git operations take an OS file lock, so the CLI and the desktop app cannot
  merge/reset the integration branch at the same time; the scheduler claims only when a
  concurrency slot is free (no lease without a heartbeat); lease recovery is scoped to
  one project; and a merged task unlocks only its own project/plan.
- Run history is durable (schema v7: `runs`, `run_tasks`, and `run_id` on executions,
  calls, events, plans, usage and acceptances). The board still shows and switches past
  runs after an app restart; membership comes from explicit run/task rows, not
  `updated_at` time windows. Calls and usage are filtered by run id.
- Saving a new plan refuses while a task still has an ACTIVE execution, instead of
  cancelling work that a worker is still writing.
- `/api/overview` caches each project's git/acceptance snapshot for 10 s and invalidates
  it when a job starts or finishes; a hidden page stops polling. Acceptance reports its
  current step (tests → commands → contract → Manager) to the page.

- New preset `zhipu-free` (智谱 BigModel, China mainland, one key `ZHIPU_API_KEY`): Manager,
  Architect and Developers on the free GLM-4.7-Flash, Reviewer on the free GLM-4.6V-Flash
  (Manager and Reviewer may not share a model) with GLM-4-Flash-250414 as its fallback;
  concurrency 1, timeout 300 s. `ai-dev-team use-preset zhipu-free`; the default preset is
  unchanged. Model ids are `zhipuai/<model>`, OpenCode's own provider id for
  open.bigmodel.cn, so Developers need no model_map.
- Providers can set `litellm_provider` (call `<prefix>/<model>` as `<litellm_provider>/<model>`,
  e.g. zhipuai -> openai at `https://open.bigmodel.cn/api/paas/v4`) and `key_url` (shown
  when the key is missing). `config-check` now also prints each problem in Chinese.
- `opencode-check` passes the saved provider keys to `opencode models`, so providers that
  read their key from the environment list their models.
- 模型设置: for a provider without an online model list, the picker shows only the models
  configured for that provider; the Developer routing picker follows the routing model's
  provider instead of always OpenRouter.

- 团队协作 (live team view) at the top of 项目与运行: Manager / Architect / Developer /
  Reviewer as four blocks joined by thick lines. A line changes colour and its dashes flow
  in the handoff's direction while that handoff is happening (规划, 分配任务, 送审, 返工,
  通过/验收; task transitions and plan/acceptance events from the last 8 s). A block gets a
  rotating colour ring while its model call is in progress; all Developers share one block
  with a badge per active Developer and its task. Polls `GET /api/flow?project=` every
  1.5 s while the page is visible; respects prefers-reduced-motion; no external assets.
- Model calls are now written when they start (status `RUNNING`) and completed in place
  when they end (schema v5: `model_calls.finished_at`, old databases migrated on start).
  The reviewer process has no database, so the pipeline keeps a RUNNING placeholder while
  it waits and replaces it with the reviewer's real calls. A RUNNING row older than 900 s
  (LLM) / 2100 s (OpenCode) is from a process that died: it never shows as thinking and
  the call log shows it as 已中断; in-progress calls show as 进行中.

- 模型设置: clicking a main model (or a Developer routing model) opens a picker under the
  box with OpenRouter's live model list: free models first, ranked "strongest first" by
  the price of their paid twin (OpenRouter publishes no capability score), then paid
  models by price. Filtered per role (Manager/Architect/Reviewer: JSON output;
  Developer: tool calls), with a search-as-you-type box and "显示全部". `GET /api/model-catalog`,
  cached 10 minutes; offline it says so and typing an ID still works.
- Rate limits (429) on free models: each model call now retries 5 times with waits of
  5, 10, 20, 40, 60 s (Retry-After wins) before its fallback model. Tunable with
  `defaults.transient_retries` / `defaults.retry_backoff_s` in agents.yaml.
- A review that still fails on a rate limit waits 60 s and runs once more instead of
  leaving the task in REVIEWING. Reviewer process timeout 600 → 900 s.
- Free preset: the Reviewer (gemma-4-31b-it:free) now falls back to
  nemotron-3.5-super-vl:free. Existing installs: `ai-dev-team use-preset openrouter-free`.
- 模型设置 → 测试 retries a 429 twice and says it is a rate limit, not a bad config.
- Fix (desktop app): every button that starts a job (添加, 规划, 运行, 验收…) failed with
  `No such option: -m`. Jobs re-launch `sys.executable -m ai_dev_team`, and in the packaged
  app `sys.executable` is the app itself. The app now understands `-m ai_dev_team` and
  `-m ai_dev_team.review_worker`; the dmg smoke test checks it.
- Model call log: every Manager / Architect / Reviewer call keeps its full prompt and reply,
  every OpenCode run keeps its prompt and stdout/stderr (SQLite table `model_calls`, schema
  v4, 200k chars per side). The board has a new "模型调用记录（输入 / 输出）" section: click a
  row to see input and output side by side; click a task to show only its calls. API:
  `GET /api/calls?project=&task=`, `GET /api/calls/<id>`. Logging failures never stop a run.
- Default model config is now the OpenRouter free preset (`config/agents.yaml` = `openrouter-free`), the same as the desktop app. DeepSeek/DashScope are configured by hand. The old config is kept as a test fixture.
- Test and acceptance commands that say `python` or `python3` now run the project's
  `.venv`/`venv` interpreter, else `$VIRTUAL_ENV`, else whichever of `python`/`python3` is
  on PATH. macOS has no `python`, so such checks used to fail with exit 127.
- Lint: ruff pinned to 0.17.6 and run in the PR workflow; `build.py` cleaned up.
- `build_dmg.sh`: `PYTHON=` paths with spaces work. `docs/MAC_APP.md`: architecture and
  Gatekeeper notes for the unsigned dmg.

- `packaging/desktop/build_dmg.sh`: one script builds the macOS app and the dmg from a
  clean checkout — venv, dependencies, PyInstaller, dmg, self-check. `--no-smoke`,
  `--fresh` and `--open`; it fails loudly if the app or the dmg is missing.
- README and `docs/MAC_APP.md` explain which of the two install paths to use
  (self-contained dmg vs. app with a venv outside the bundle).

## 0.7.0 — Desktop app for macOS, Windows and Linux

- The app opens in its own window (pywebview), no browser. Falls back to the browser
  when a machine has no webview.
- Self-contained builds with Python inside (PyInstaller): `.dmg` for macOS (Apple
  Silicon), `.zip` with `AI Dev Team.exe` for Windows, `.tar.gz` for Linux.
- GitHub Actions builds all three on every pull request; a `v*` tag publishes a Release.
- First start uses the free OpenRouter preset; settings live in the per-user app folder.
- OpenRouter presets (`openrouter`, `openrouter-free`) and `ai-dev-team use-preset`.
- `ai-dev-team desktop` runs the same window from a source install.
- Final acceptance in three layers. The Manager now writes how each completion criterion
  will be checked (a command, or a manual step) and the plan is saved. When every task is
  done, `ai-dev-team acceptance` runs those commands and the full test suite on the
  integration branch (exit codes decide, the Manager cannot overrule them), then the
  Manager lines the evidence up against each criterion: no evidence, no "met", and manual
  criteria always go to you. Screenshots the checks save under `.ai-dev-team/acceptance/`
  show up in the app. You finish with `accept` or `reject --note ... --replan` (the note
  becomes the next planning request), or the buttons in card ③ of the app. Check commands
  run without a shell, with API keys scrubbed; deleting, network, sudo, inline code and
  paths outside the repo are refused. SQLite schema 3 adds `plans` and `acceptances`.

## 0.6.0 — Mac app + one unified page

- `ai-dev-team ui` is now one page with tabs: 项目与运行 / 看板 / 模型设置.
- 项目与运行 does everything without a terminal: add a project (with a native macOS folder picker),
  preview the plan or plan and save it, rehearse a run or run for real, process the merge queue,
  recover, and see the integration branch and its merge command. Every action runs as a
  background job with a live log and a Stop button (SIGINT, then SIGKILL).
- Jobs are a fixed whitelist of `ai-dev-team` commands with validated arguments, never a
  shell. Only one mutating job runs per project at a time. 退出 stops the jobs and the server.
- `run --dry-run` now rehearses on a copy of the database, so real task states never change.
- `packaging/macos/build_app.sh` builds `AI Dev Team.app` on the Mac. The app environment lives
  in ~/Library/Application Support/AI Dev Team and survives updates. The script captures the login
  PATH plus the opencode, git and swift locations. Options: `--install`, `--dmg`, `--sign`.
- The UI tries ports 8765 to 8775 and writes its URL to a file, so the app reuses a running server.

## 0.5.0 — P2 worktrees + OpenCode, P4 merge queue, P6 dashboard, P7 resilience

P2
- `WorktreeManager`: one worktree + branch `aidt/<project>/<task>` per task under
  ~/.ai-dev-team/worktrees, started from the integration branch (so dependencies are in).
  Reused on rework; a deleted or broken worktree is rebuilt from its branch. Refuses
  main/master/develop/trunk and any branch not under `aidt/`. Per-repo lock for git updates.
- `OpenCodeExecutor` rewritten for the OpenCode V2 CLI: cwd = worktree (V2 has no --dir),
  `--model`, `--standalone`, `--auto`, `--archived`, picked by probing `opencode run --help`;
  provider keys passed in env; own process group, whole group killed on timeout/cancel;
  `opencode.model_map` for differing model ids. Prompt forbids commit/merge/branching and
  deleting tests.
- `--opencode` now runs both Developers in parallel. New `opencode-check` command.
P4
- `MergeQueue`: serialized merge into `aidt/<project>/integration` (never main), conflict →
  REWORK with markers left in the task worktree, post-merge regression tests on integration
  with automatic undo, idempotent completion after a crash, worktree/branch cleanup.
- Conflict markers left in a diff fail the test gate. New `merge` and `integration` commands.
P6
- `/dashboard` in `ai-dev-team ui`: counts by status, tasks with deps/worker/model/rework/
  last review/branch, recent events, model usage; auto-refresh 5 s. OpenCode section in the
  settings page.
P7
- Same-model retry with exponential backoff and Retry-After on 429/5xx/timeouts before any
  fallback (the Reviewer no longer fails on a single rate limit).
- `run` resumes tasks stuck in TESTING / REVIEWING / MERGE_QUEUED after a crash.
- Tests never read the real ~/.ai-dev-team. 63 tests incl. end-to-end runs with a fake
  OpenCode: parallel + dependent tasks, merge conflict and resolution, regression undo,
  reviewer disagreement → BLOCKED, timeout kills child processes, corrupted worktree,
  crash after merge, crash mid-merge, main untouched (incl. the user's uncommitted files).

## 0.4.0 — local model-settings page
- `ai-dev-team ui`: local page (127.0.0.1 only, random token) to set each agent's
  provider, model, reasoning and ordered fallbacks, Developer routing by complexity,
  providers/API base and run defaults. Live validation with the same rules as the CLI
  (Manager != Reviewer model, Reviewer never falls back to Manager's model) plus warnings.
- "Test" button per model: one tiny real completion, shows latency/tokens or the error.
- API keys stored in ~/.ai-dev-team/secrets.env (chmod 600), never shown back;
  environment variables still win. Saving keeps a backup in config/backups/.
- Scheduler now uses `developer_routing` (simple/complex from the Architect) to pick the
  Developer model per task.
- Stdlib HTTP server, no new dependencies. 48 tests.

## 0.3.1 — Swift / Xcode support for MiniTot
- Test-file detection recognises `*Tests.swift`, `*Test.swift` and `*Tests/` folders, so
  deleted XCTest/Swift Testing files and removed `XCTAssert`/`#expect` lines are flagged.
- Ignores `.build`, `DerivedData`, `xcuserdata`, `.swiftpm`, `*.xcresult` as non-changes.
- Example `.ai-dev-team.yaml` with `swift test` and `xcodebuild test` templates.

## 0.3.0 — P3 test gate + independent Reviewer + rework loop

Added
- `Tester`: runs the target repo's own checks from `.ai-dev-team.yaml` (`test_commands`),
  else auto-detects pytest / npm / cargo / go / swift. No shell, timeout, API keys and
  tokens stripped from the environment.
- `gitdiff.collect_diff`: committed + uncommitted + untracked changes vs the base branch
  (read-only), flags deleted test files and removed assertions, ignores build junk.
- `Reviewer`: model call in a separate process (`python -m ai_dev_team.review_worker`),
  fresh session, input = task, criteria, earlier fixes, diff, test report only. Never the
  Developer's output.
- Veto guardrails that can only tighten a verdict: failing tests, empty diff, deleted
  tests, critical/major findings or score < 70 turn PASS into REWORK. REWORK always
  carries concrete required fixes.
- `ReviewPipeline`: TESTING -> tests (fail -> REWORK with test output) -> REVIEWING ->
  PASS -> MERGE_QUEUED / REWORK -> READY with fixes / BLOCKED. Reviewer errors keep the
  task in REVIEWING for retry. Runs outside the Developer semaphore.
- CLI: `review <task> --workspace`, `test-check --workspace`, `run --review/--no-review`.
- 39 tests (14 new, using real Git repos and the real review subprocess).

## 0.2.0 — P1 durable scheduler + per-agent model config

Added
- `config/agents.yaml`: per-agent provider, model ID, API-key env var, reasoning level and
  fallbacks. Default: Manager Qwen4-Max (DashScope), Architect/Reviewer DeepSeek-V4-Pro,
  Developer A/B DeepSeek-V4.1-Flash. Config refuses Manager == Reviewer model, and the
  Reviewer never falls back to the Manager's model.
- Atomic task claims with `BEGIN IMMEDIATE` + conditional UPDATE; partial unique indexes
  guarantee one active execution per task and per worker.
- Worker leases with heartbeat renewal; `recover_expired_leases()` on every start returns
  crashed work to READY without counting it as a rework attempt; a returning zombie
  worker is rejected.
- Dependency readiness (`promote_ready`), cycle / unknown-dependency rejection on insert.
- Review application: PASS -> MERGE_QUEUED (only after a PASS review), REWORK carries the
  reviewer's required fixes into the next attempt, 3-rework limit -> BLOCKED +
  MANAGER_REPLAN event. Idempotent merge record (duplicate events never merge twice).
- `DurableScheduler`: two developers, `asyncio.Semaphore(2)`, stops at TESTING for P3.
- LiteLLM SDK client: JSON output validated by Pydantic, one repair retry per model,
  ordered fallbacks, token usage stored in `model_usage`.
- LangGraph planning graph Manager -> Architect -> validate (retries Architect with the
  concrete problems, up to 3 times).
- CLI: `config-check`, `project-add`, `plan`, `tasks`, `events`, `recover`, `run`.
- 25 tests (concurrency with 8 threads x 20 tasks, restart recovery, rework limit,
  idempotent merge, DAG order, LLM fallback with mocked provider).

Not yet done (honest boundary)
- No real model or OpenCode call has been made; model IDs must be verified.
- Test gate / Reviewer model call (P3), per-task Git worktrees and merge queue (P4).
- `run --opencode` is limited to one developer until P4 provides isolated worktrees.
