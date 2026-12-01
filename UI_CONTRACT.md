# AI Dev Team — UI Functional, API & Test Contract (`UI_CONTRACT.md`)

All UI redesign changes MUST preserve 100% of existing business logic, backend API contracts, and automated test selectors.

## 1. Preserved Backend Routes & Payloads (`settings_server.py`)
- **HTML & Static Assets**:
  - `GET /` → `app.html` (`?token=...`)
  - `GET /dashboard` → `dashboard.html` (`?token=...&embed=1&project=...&run=...`)
  - `GET /settings` → `settings.html` (`?token=...&embed=1`)
  - `GET /i18n.js` (NO token required; must be included via `<script src="/i18n.js"></script>` in all 3 HTML files; pages MUST NOT duplicate `STATUS` map literals)
  - `GET /theme.js` (NO token required; must be included via `<script src="/theme.js"></script>` in all 3 HTML files)
  - `GET /ui.css` (NEW shared token/component stylesheet; NO token required, served alongside `/app.css`, `/dashboard.css`, `/settings.css`)
  - `GET /app.css`, `/app.js`, `/dashboard.css`, `/dashboard.js`, `/settings.css`, `/settings.js` (NO token required)
- **JSON / SSE Endpoints**: All existing `GET` (`/api/overview`, `/api/jobs`, `/api/jobs/<id>`, `/api/errors`, `/api/flow`, `/api/integration/diff`, `/api/acceptance/file`, `/api/dashboard`, `/api/calls`, `/api/calls/<id>`, `/api/state`, `/api/backups`, `/api/model-catalog`, `/api/events/stream`) and `POST` (`/api/jobs`, `/api/jobs/<id>/stop`, `/api/pick-folder`, `/api/prune`, `/api/shutdown`, `/api/validate`, `/api/diff`, `/api/restore`, `/api/save`, `/api/test`, `/api/key`) remain unchanged in URL, method, auth (`X-Token` header), and JSON schema.

## 2. Preserved Cross-Frame & Theme Contracts
- `theme.js`: `[data-theme-select]` (`#themeMode` with options `system`, `light`, `dark`), sets `document.documentElement.dataset.theme` (`"light"` or `"dark"`), persists `localStorage["aidt.theme"]`, syncs across iframes via `storage` event.
  - **Test assertion (`test_display_mode_switches_and_persists`)**:
    - `getComputedStyle(document.body).backgroundColor` MUST evaluate to `rgb(11, 12, 15)` (`#0b0c0f`) in dark mode and `rgb(246, 246, 244)` (`#f6f6f4`) in light mode.
- `app.html` ↔ `dashboard.html` / `settings.html`:
  - Single SSE connection in `app.js` (`/api/events/stream`); embedded `dashboard.html` (`?embed=1`) MUST NOT open a second `EventSource`, and instead listens for `window.postMessage` `{type: "aidt-change"}` and `{type: "aidt-project", project}`.
  - `body.embed` hides duplicate standalone header navigation & theme selector.

## 3. Preserved DOM IDs, Classes & Test Selectors

### `app.html` / `app.js` (`Projects & Runs`)
- Topbar: `.tabs button[data-tab="run|board|settings"]`, `#themeMode`, `#ready`, `#quit`, `#connBanner`.
- Views: `#runView`, `#boardView`, `#boardFrame`, `#settingsView`, `#settingsFrame`, `#toast`.
- Modals: `#diffMask` (`#diffTitle`, `#diffFiles`, `#diffBody`, `#diffClose`), `#quitMask` (`#quitTitle`, `#quitText`, `#quitCancel`, `#quitConfirm`), `trapFocus(mask, onEscape)` & `closeDiff()` global functions preserved.
- Left column (`.left`): `#projects` containing `.proj` items (`.proj.on` for active), `#npath`, `#pick`, `#nid`, `#nbranch`, `#add`.
- Center workspace (`.mid`):
  - `#flowCard`, `#flow`, `#flowSvg`, `#flowEdges`, `#ag-manager`, `#ag-architect`, `#ag-reviewer`, `#ag-developer` (each containing `.name[data-role]`, `.state`, `.model`, `.task`; `#ag-developer` also `.badges`).
  - `#detail` containing `.card` step cards with exact headings/buttons:
    - Step 1: `①` + `#req` textarea + `规划并保存任务` button (`start("plan", ...)`)
    - Step 2: `② 开发` + `开始正式开发`, `处理合并队列`, `恢复中断任务`, `重试阻塞任务` buttons
    - Step 3: `③ 整体验收` + `开始 Manager 验收` / `重新做 Manager 验收` button + `#accnote` + `验收通过` / `打回并生成新任务`
    - Step 4: `④ 检查集成分支，合并到 main` + `合并到 <branch>` + `查看 diff`
    - Empty state when no project: contains text `"添加项目后"`.
    - No saved plan state: contains text `"还没有保存的规划"`.
    - No merge commits state: contains text `"还没有完成合并的任务"` or hides `合并到 main` button.
- Right column (`.right`): `#jobs` (`.job`), `#errCard`, `#errList`, `#logTitle`, `#log`, `#stop`.
- Responsive rule: below `1040px` width, `#runView .mid` stacks below `#runView .left` (`m.top >= l.bottom - 1`) with zero horizontal overflow (`scrollWidth <= innerWidth + 1`).

### `dashboard.html` / `dashboard.js` (`Board`)
- Header: `#navSettings`, `#project`, `#stamp`, `#themeMode`, `#viewTable`, `#viewCards`.
- Status & Run: `#connBanner`, `#runbar`, `#counts`, `#runHint`.
- Task Views: `#tableView` (`#tasks` tbody with `tr` elements whose first `td` has `position: sticky`), `#cardView` (`.taskcard` elements, visible by default at `<=720px` / `390px` viewport with `#viewCards[aria-pressed="true"]`).
- Task click behavior: clicking/pressing Enter on `#tasks tr` toggles `taskFilter` and updates `#callFilter` to include the task ID (`p1:T1`) AND surfaces the filtered call logs / task details without requiring manual discovery of a closed accordion.
- `<details data-det-key="...">` open state MUST persist across `load()` refreshes (`saveOpenDetails` / `restoreOpenDetails`).
- Observability & Modal: `#events`, `#usage`, `#calls`, `#callFilter`, `#callBox` (`#callTitle`, `#callIn`, `#callOut`, `#copyIn`, `#copyOut`, `#closeCall`) with keyboard focus trap and Escape close.

### `settings.html` / `settings.js` (`Model Settings`)
- Header: `#themeMode`, `#navBoard`.
- Validation & Backups: `#checkbox`, `#saveState`, `#previewDiff`, `#restoreBackup`, `#checks`, `#diffWrap`, `#cfgDiff`, `#liveCard`, `#liveModels`.
- Agents & Config:
  - `#agents` containing `.card` per agent, each with `input.model` attached via `attachPicker(model, ...)` + `.picker .pi[data-val]` keyboard navigation (`ArrowDown`, `ArrowUp`, `Enter`, `Escape`).
  - Function names preserved in global scope (asserted by `test_settings_ui.py`): `applyRecommended`, `autoSave`, `removeProvider`, `addProvider`, `attachPicker`.
  - No `id="save"` or `id="reload"` buttons; no `prompt(` calls.
  - `#routing`, `#opencode`, `#providers` tbody, `#newProvider`, `#addProvider`, `#defaults`, `#keepDays`, `#prune`, `#pruneHint`, `#toast`, `#models` datalist.
- Page text includes `"模型设置"` and `"推荐"`.

## 4. Ownership Split (Zero-Conflict Implementation)
- **Developer A**: `src/ai_dev_team/ui.css`, `src/ai_dev_team/settings_server.py` (serve `/ui.css`), `src/ai_dev_team/theme.js` / `src/ai_dev_team/i18n.js` (only if small shared helpers needed; keep existing public API intact).
- **Developer B**: `app.html`/`app.css`/`app.js`, `dashboard.html`/`dashboard.css`/`dashboard.js`, `settings.html`/`settings.css`/`settings.js`.
