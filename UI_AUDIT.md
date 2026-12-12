# AI Dev Team — Phase 1 UI Audit (`UI_AUDIT.md`)

## 1. Current Page Structure & Navigation Hierarchy

The application UI is a zero-build, vanilla HTML/CSS/JS web console served by `src/ai_dev_team/settings_server.py` (embedded in macOS/desktop WebView via `desktop.py` or opened in a browser with token auth `?token=...`).

- **Shell (`/` → `app.html`, `app.css`, `app.js`)**:
  - Sticky/top navigation bar (`.top`) with brand title (`AI Dev Team`), 3 tab buttons (`项目与运行` / `看板` / `模型设置`), theme selector (`#themeMode`), readiness pill (`#ready`), and Quit button (`#quit`).
  - `Projects & Runs` (`#runView`) renders inline.
  - `Board` (`#boardView`) and `Model Settings` (`#settingsView`) render inside `<iframe id="boardFrame">` and `<iframe id="settingsFrame">` with `?embed=1`, receiving `postMessage` sync (`aidt-change`, `aidt-project`) from the parent shell so only one SSE stream (`/api/events/stream`) is kept open.
- **Board (`/dashboard` → `dashboard.html`, `dashboard.css`, `dashboard.js`)**:
  - Standalone header (hidden when `body.embed` is active; `.theme-select` hidden in embed mode).
  - Run bar (`#runbar`) + expandable run history (`details.history`) + live active model chips (`.livebar`).
  - Status count chips (`#counts`).
  - Task execution view (`#tableView` on desktop, `#cardView` on narrow viewports or toggle).
  - Collapsible Run Details (`details.more`) containing Recent Events (`#events`), Model Usage (`#usage`), and Model Call Logs (`#calls`) + modal `#callBox` for inspecting full prompt/output text.
- **Model Settings (`/settings` → `settings.html`, `settings.css`, `settings.js`)**:
  - Standalone header (hidden when `body.embed` is active).
  - Validation status & diff/backup card (`#checkbox`), Live running models card (`#liveCard`).
  - Agent Model cards grid (`#agents`), collapsible Developer complexity routing (`details.adv`), OpenCode settings (`#opencode`), Providers & API Keys table (`#providers`), Runtime defaults (`#defaults`), and History pruning (`#keepDays`, `#prune`).

## 2. Existing Components, Design Tokens & Dependencies

- **Shared Scripts**:
  - `src/ai_dev_team/i18n.js` (`window.AIDT`): Single vocabulary source (`status`, `job`, `call`, `review`, `role`, `roleHint`, `acceptance`, `criterion`, `decidedBy`, `testCause`) and basic criterion colors.
  - `src/ai_dev_team/theme.js` (`window.AIDTTheme`): Manages `system` / `light` / `dark` via `localStorage["aidt.theme"]`, sets `document.documentElement.dataset.theme` and `colorScheme`, syncs across same-origin iframes via `storage` events.
- **Design Tokens (Fragmented across 3 separate CSS files)**:
  - `app.css`: `--bg:#f6f6f4`, `--card:#fff`, `--ink:#1d1d1f`, `--mute:#6e6e73`, `--line:#e3e3e0`, `--accent:#2f5bea`, `--red:#c62828`, `--green:#1f8a4c`, `--warn:#b26a00` (dark: `--bg:#0b0c0f`, `--card:#15171b`, `--ink:#f2f3f5`, `--mute:#9aa0aa`, `--line:#2a2e36`, `--accent:#7aa2ff`, `--red:#ff8a8a`, `--green:#71d39a`, `--warn:#ffd28a`).
  - `dashboard.css`: Only defines `--bg`, `--card`, `--ink`, `--mute`, `--line`, `--accent` (`--on-accent` in dark), while hardcoding `#1f8a4c`, `#c62828`, `#b26a00`, `#fafaf8`, `#eef1fd`, `#1b2740`, etc. across 40+ rules.
  - `settings.css`: Uses `--ok`, `--warn`, `--err`, `--accent` (different names from `app.css`) and hardcodes `#fff4c2`, `#fafaf8`, `#eef1fd`, etc.
- **Zero external frontend dependencies**: Pure DOM helpers (`el(...)`), native `<details>`, `EventSource`, `fetch`. Preserved backend APIs:
  - `GET`: `/api/overview`, `/api/jobs`, `/api/jobs/<id>?since=N`, `/api/errors`, `/api/flow`, `/api/integration/diff`, `/api/acceptance/file`, `/api/dashboard`, `/api/calls`, `/api/calls/<id>`, `/api/state`, `/api/backups`, `/api/model-catalog`, `/api/events/stream`.
  - `POST`: `/api/jobs`, `/api/jobs/<id>/stop`, `/api/pick-folder`, `/api/prune`, `/api/shutdown`, `/api/validate`, `/api/diff`, `/api/restore`, `/api/save`, `/api/test`, `/api/key`.
- **Existing Test Contracts (`tests/test_ui_smoke.py`, `tests/test_settings_ui.py`)**:
  - `i18n.js` loaded without token on `/`, `/dashboard`, `/settings`.
  - `#themeMode` (`[data-theme-select]`), `#projects .proj`, `#detail .card`, `#flow`, `#diffMask`, `#quitMask`, `#tasks`, `#cardView`, `#viewTable`, `#viewCards`, `#callBox`, `#callFilter`, `#agents input.model`, `.picker .pi[data-val]`.
  - Exact step labels (`② 开发`, `③ 整体验收`, `开始正式开发`, `处理合并队列`, `开始 Manager 验收`) and status chip/table rendering.

## 3. Data Displayed Per Section

- **Projects & Runs**: Registered projects (`id`, `name`, `repo_path`, `default_branch`, task counts, integration commit count, `repo_ok`), configuration readiness problems (`ov.problems`), live 4-role collaboration state (`roles: {manager, architect, developer, reviewer}` with `thinking`, `elapsed_s`, `model`, `activity`, `task_id`, `task_title`, `count`, `active[]`; `edges[]` with `from`, `to`, `label`, `active`, `last_at`), effective concurrency, 4-step lifecycle controls (`① 规划`, `② 开发/合并/恢复/重试阻塞`, `③ 整体验收` with criteria/command outputs/screenshots/verdict note, `④ 集成分支 diff & 合并到 main`), operation history (`jobsCache`), recent errors (`failed_jobs` + `obs` log ring), and streaming job logs.
- **Board**: Active/historical runs (`runs[]`, `run`), live models (`active[]`), task counts (`counts{}`), tasks (`id`, `title`, `status`, `depends_on`, `assigned_worker`, `assigned_model`, `active_model`, `active_role`, `retry_count`, `max_retries`, `rework_notes`, `last_error`, `last_review`, `branch_name`, `updated_at`), events (`events[]`), model usage (`usage[]`), and LLM/OpenCode call logs (`calls[]`, `/api/calls/<id>`).
- **Model Settings**: Validation errors/warnings, live running models, per-agent configuration (`provider`, `reasoning`, `model`, `fallbacks`), developer complexity routing (`simple`, `complex`), OpenCode executor (`auto_approve`, `model_map`), providers (`api_key_env`, `api_base`, `max_concurrency`, secret source status), defaults (`timeout_s`, `max_retries`, `max_concurrency`, `lease_seconds`), backups/diff, and history retention pruning.

## 4. Usability Problems & Visual Inconsistencies (Observed in Code & Before Screenshots)

### Critical (P0)
1. **Unbalanced 3-Column Layout & Viewport Clipping (`Projects & Runs`)**:
   - `#runView` uses fixed `300px | 1fr | 44%` columns. At `1440×900`, `.mid` is squeezed to ~450px, pushing Steps ②, ③, ④ completely below the fold and cutting off the Step ① submit button (`projects-runs-light.png`). Meanwhile `.right` dedicates ~70% of vertical space to an empty black `<pre id="log">` placeholder.
2. **Providers Table Horizontal Clipping (`Model Settings`)**:
   - In `settings-light.png` at `1440×900` (inside `1040px` `main`), `#providers` uses fixed inline input widths (`180px`, `230px`, `150px`) plus 3 buttons (`保存 Key`, `删除 Key`, `删除厂商`), overflowing `.card` and clipping the action buttons on the right edge behind horizontal scroll.
3. **Hidden / Disconnected Task Call Inspection (`Board`)**:
   - Clicking a task row sets `taskFilter` and reloads `#calls`, but `#calls` lives inside `<details class="more">` which is collapsed by default. Clicking a task appears to do nothing unless the user scrolls down and manually opens `运行详情`.
4. **Incomplete Status Summary & Poor Blocked/Active Visibility (`Board`)**:
   - `#counts` only shows 5 chips (`全部任务`, `就绪`, `等待依赖`, `阻塞`, `完成`), omitting in-progress tasks (`RUNNING`/`ASSIGNED`/`TESTING`/`REVIEWING`/`REWORK`) and `FAILED`. In `board-light.png`, Total = 3 while visible sub-chips sum to 2 (`1 blocked + 1 completed`), creating immediate numerical confusion. Chips are not clickable filters.
5. **Unclear Agent Execution & Blocked Visibility (`Projects & Runs`)**:
   - `.agent.thinking` uses a spinning rainbow `conic-gradient` border (visual noise, non-restrained), model IDs and developer task badges truncate mid-word (`deepseek/deepseek-...`, `developer-a · Implement dar...`), and there is no clear indication when an agent/pipeline is **blocked** or has **failed tasks / errors** waiting for attention.

### Major (P1)
6. **Always-Expanded Add Project Form Crowds Sidebar (`Projects & Runs`)**:
   - "添加项目" stays permanently open below `#projects`, taking >55% of the left column even when projects already exist.
7. **Flat, Hard-to-Read Errors & Logs (`Projects & Runs`)**:
   - `#errCard` renders raw `<details><summary>` lines without error code/severity classification, timestamps, or direct link to the failing job log; `#log` lacks status badge, copy/clear/wrap controls, or clean header separation.
8. **Inefficient Task Table Layout (`Board`)**:
   - `rework_notes` and `last_error` expand inline inside the `任务` title cell, stretching row heights unevenly; `依赖` prints raw IDs (`minitot:T1`) without indicating whether the dependency is resolved or blocking; `最近审核 / 测试` shows noisy fallback text (`无审核记录（看返工原因）`) instead of concise structured badges.
9. **Repetitive, Overly Tall Model Settings Form (`Model Settings`)**:
   - 5 agent cards in a 2-column grid leave an orphan 5th card (`reviewer`) and stretch the page to 2330px tall (`settings-light.png`). There is no at-a-glance comparison table across agents, and test results (`div.result`) occupy unstyled text blocks with no clear status pill.
10. **Fragmented Design Tokens & Inconsistent Component Styling**:
    - Three separate CSS files repeat `:root` and `[data-theme="dark"]` with different token names (`--red` vs `--err`, `--green` vs `--ok`), inconsistent header heights/typography (`16px` vs `17px`), inconsistent button padding (`6px 12px` vs `3px 10px`), and inconsistent badge radii/colors.

### Minor (P2)
11. **Setup Problems Card Interrupts Workflow Hierarchy (`Projects & Runs`)**:
    - "开始前还需要" injects between `#flowCard` and the selected project's steps rather than appearing as a dismissible/compact top readiness alert.
12. **Hidden Observability Details on Board (`Board`)**:
    - Events, Model Usage, and Call Logs are buried in one `<details class="more">` accordion instead of cleanly organized tabs or compact cards.
13. **Duplicate Inline Styles in JS/HTML**:
    - Multiple `style="..."` attributes in `app.html`, `app.js`, `settings.html`, `settings.js`, `dashboard.js` bypass CSS tokens (e.g., `#fff4c2` row flash in `settings.js` breaks dark mode contrast).
