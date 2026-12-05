# AI Dev Team — UI Design Specification (`UI_DESIGN_SPEC.md`)

## 1. Design Direction
- **Aesthetic**: Restrained, high-density multi-agent developer operations console. Neutral warm-stone light canvas (`#f6f6f4`) / deep slate dark canvas (`#0b0c0f`), crisp `#ffffff` / `#15171b` cards, `1px` hairline borders, subtle `#2f5bea` / `#7aa2ff` cobalt accent, semantic status badges (`--ok`, `--warn`, `--err`, `--info`, `--review`).
- **Explicit Anti-Patterns Avoided**:
  - No rainbow `conic-gradient` spinning borders on agent cards.
  - No oversized rounded-2xl containers, heavy drop shadows, or decorative gradients.
  - No hidden critical workflows below the fold or behind collapsed accordions.
  - No color-only status encoding (every badge pairs dot/icon + label).

---

## 2. Page-by-Page Architecture

### A. Shell & Projects & Runs (`app.html`, `app.css`, `app.js`)
1. **Unified Top Navigation (`.top`, 48px)**:
   - Brand (`AI Dev Team`), segmented tabs (`项目与运行`, `看板`, `模型设置`), theme selector (`#themeMode`), readiness status pill (`#ready`), and `退出` (`#quit`).
2. **Balanced 3-Pane Workspace (`#runView`, `250px | minmax(480px, 1fr) | 380px`)**:
   - **Left Sidebar (`.left`, 250px)**:
     - Compact `#projects` list showing project name, short path, task/completed/blocked/merge counts.
     - Collapsible `<details class="add-proj-drawer">` for `添加项目` (auto-expanded when 0 projects exist; collapsed into `+ 添加项目` toggle when projects exist so the project list stays dominant).
   - **Center Workspace (`.mid`, flexible primary column)**:
     - Compact Project Header + Setup Alert Banner (`ov.problems` rendered as a compact top warning strip with action buttons `去模型设置`, `检查 OpenCode`, `检查配置` instead of blocking workflow cards).
     - **4-Agent Collaboration Pipeline (`#flowCard`)**:
       - Responsive 4-column horizontal flow (`Manager → Architect → Developer → Reviewer`) on desktop (`>=920px` center width or container `@container (min-width: 640px)`), gracefully wrapping to `2×2` on narrower widths.
       - Each agent node displays: Role name + bilingual sublabel, clear state pill (`思考中 Xs` / `N 个在开发` / `阻塞` / `空闲`) using crisp border + dot (no rainbow spin), readable model chip, current task title, and developer active-worker badges.
       - Directional SVG handoff connectors with active highlight & tooltip timestamp, plus clear legend (`执行中` / `交接中` / `阻塞` / `空闲`).
       - Marks `blocked` visual state when project has blocked/failed tasks or error state relevant to execution.
     - **2×2 Workflow Steps Grid (`#detail .steps-grid`)**:
       - `① 写需求与规划` (`#req` + `规划并保存任务`) and `② 开发与合并控制` (`开始正式开发`, `处理合并队列`, `恢复中断任务`, `重试阻塞任务` + effective concurrency chip) sit side-by-side in row 1 (full-width on narrow viewports) so Steps ① and ② are immediately visible above the fold.
       - `③ 整体验收` and `④ 检查集成分支，合并到 main` sit in row 2 (expanding cleanly when criteria/screenshots/commits are present).
   - **Right Observability Pane (`.right`, 360–400px)**:
     - **操作记录 (`#jobs`)**: Compact status dot + label + relative/clock timestamp (`max-height: 170px`).
     - **最近错误 (`#errCard`)**: Classified error items with severity/code pill (`JOB_FAIL` / `ERROR` / `WARN`), project tag, hint preview, and one-click `查看日志` / expandable tail.
     - **实时日志 (`#logCard`)**: Dark monospace terminal card with status pill in header, `复制` button, `清空/滚到底` helper, and `停止` button; bounded height (`min-height: 220px`, `flex: 1`) so it doesn't create a massive dead void when idle.
   - **Responsive (`<=1120px` / `<=1040px`)**: Stacks `.left`, `.mid`, `.right` cleanly with zero horizontal overflow (`scrollWidth <= innerWidth + 1`).

### B. Board (`dashboard.html`, `dashboard.css`, `dashboard.js`)
1. **Run Summary & Live Models (`#runbar`)**:
   - Single compact card displaying current/selected run, status badge, timestamp, live running/failed counters, expandable run switcher (`details.history`), and live active models strip (`.livebar`).
2. **Complete Clickable Status Filter Strip (`#counts`)**:
   - Displays: `全部任务` (Total), `进行中` (`RUNNING` + `ASSIGNED` + `TESTING` + `REVIEWING` + `REWORK`), `就绪` (`READY`), `等待依赖` (`PENDING`), `阻塞/失败` (`BLOCKED` + `FAILED`), `完成` (`COMPLETED`).
   - Clicking any chip filters the task table/cards immediately (with active highlight); includes quick text filter input (`#taskSearch`) to search by task ID, title, or worker.
3. **Task Execution Table / Cards + Inline Task Inspector (`#boardWorkspace`)**:
   - **High-Density Table (`#tableView`)**:
     - Sticky first column (`状态` badge), concise `任务` (`id` + `title` + `branch_name` + compact error/rework indicator badge, keeping expandable detail cleanly accessible), `依赖` (structured `.dep-chip` pills showing `✓` if dependency is `COMPLETED`/`MERGED`, `✕` if `BLOCKED`/`FAILED`, neutral otherwise), `执行` (worker + live/assigned model dot), `返工` (`retry_count/max_retries` highlighted when >0), `最近审核 / 测试` (clean semantic badge), `更新`.
     - Blocked/Failed rows get subtle left-accent / tinted row highlight for instant triage.
   - **Task Detail & Call Log Drawer (`#taskDrawer`)**:
     - Clicking or pressing Enter on a task row/card updates `taskFilter`, displays `#callFilter`, AND opens/populates `#taskDrawer` beside/above Run Details showing: Task status + ID + title, dependency status list, full `rework_notes` and `last_error`, and the filtered Model Calls for that task (clicking any call opens `#callBox`).
4. **Visible Run Details Tabs/Sections (`#runDetails`)**:
   - Replaced the single hidden `<details class="more">` with a clean tabbed/sectioned Run Observability panel (`调用记录`, `最近事件`, `模型用量`) visible directly on the Board so observability data is never buried; preserves `#events`, `#usage`, `#calls`, `#callFilter`.

### C. Model Settings (`settings.html`, `settings.css`, `settings.js`)
1. **Validation & Backup Header (`#checkbox`) + Live Active Models (`#liveCard`)**:
   - Compact status summary (`✓ 配置有效` / warnings / errors), `#saveState` auto-save indicator, `#previewDiff`, `#restoreBackup`, and expandable `#diffWrap`.
2. **Agent Model Comparison Matrix (`#agentCompare`)**:
   - Compact summary table at the top of `Agent 模型` comparing all configured agents side-by-side (`Agent`, `角色`, `厂商`, `主模型`, `推理强度`, `备用数`, `快捷操作` → jump to card / test).
3. **Structured Agent Configuration Grid (`#agents`)**:
   - Clean 2-column grid (`minmax(420px, 1fr)`) where an odd last card (`reviewer`) spans full width (`grid-column: 1 / -1` at `>=920px`) or arranges neatly without awkward void.
   - Compact card layout: Header (`id`, role badge, role hint), Row 1 (`厂商` select + `推理强度` segmented pill group synced with accessible control), Row 2 (`主模型` input with autocomplete picker + `测试` + `推荐`), Row 3 (`备用模型` compact textarea + `依次测试全部` + inline status pill output `.result`).
4. **Side-by-Side Secondary Configuration Panels**:
   - `Developer 复杂度路由` (`#routing`) and `OpenCode 执行器` (`#opencode`) paired in a 2-column `.settings-pair` grid on desktop (`details.adv` kept accessible and clean).
   - `运行参数` (`#defaults`) and `历史数据` (`#keepDays`, `#prune`) paired in a 2-column `.settings-pair` grid.
5. **Unclipped Full-Width Providers & API Keys Table (`#providers`)**:
   - Flexible column widths (`table-layout: auto` with `min-width: 0` inputs and `width: 100%` inside bounded `td`s, action buttons grouped neatly in a compact `.btn-group` with `flex-wrap: nowrap`) so **nothing clips horizontally** at `1040px`–`1440px` while still handling narrow mobile screens via clean wrapping/scroll.
