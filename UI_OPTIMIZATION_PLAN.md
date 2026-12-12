# AI Dev Team — Prioritized UI Optimization Plan (`UI_OPTIMIZATION_PLAN.md`)

## Priority Classification

### P0 — Critical Usability & Layout Fixes
| ID | Area | Problem | Target Files | Change |
|---|---|---|---|---|
| P0-1 | Projects & Runs | Fixed `300px \| 1fr \| 44%` layout squeezes `.mid` and pushes Steps ②–④ off-screen while `.right` wastes vertical space on an empty log box | `app.css`, `app.js`, `app.html` | Rebalance to `250px \| minmax(480px, 1fr) \| 380px`, place Steps ①–④ in a `2×2` `.steps-grid` on desktop, bound `.jobs` and `.logcard` heights cleanly |
| P0-2 | Model Settings | `#providers` table overflows horizontally and clips `保存 Key` / `删除厂商` buttons at `1040px` | `settings.css`, `settings.js`, `settings.html` | Remove fixed `180px`/`230px`/`150px` inline widths; use responsive column sizing + `width: 100%` inputs + compact button group so all columns fit cleanly without horizontal clipping |
| P0-3 | Board | Clicking a task row filters `#calls` inside a collapsed `<details class="more">` accordion, giving zero visible feedback | `dashboard.html`, `dashboard.js`, `dashboard.css` | Add visible `#taskDrawer` (Task Detail & Filtered Calls inspector) and make Run Observability (`#calls`, `#events`, `#usage`) directly accessible via clean tabs |
| P0-4 | Board | `#counts` omits in-progress & failed counts (`total != sum of chips`) and chips are non-interactive | `dashboard.js`, `dashboard.css` | Include `进行中` and `阻塞/失败` counts so every task is accounted for; make status chips interactive filter toggles + add `#taskSearch` |
| P0-5 | Projects & Runs | Agent collaboration card uses distracting rainbow `conic-gradient` spin, truncates model/task names, and lacks a blocked indicator | `app.css`, `app.js`, `app.html` | Replace rainbow spinner with clean `--accent` border + pulse dot; add `.agent.blocked` state; improve text sizing/wrapping and responsive 4-col / 2×2 pipeline |

### P1 — Major Visual & Interaction Improvements
| ID | Area | Problem | Target Files | Change |
|---|---|---|---|---|
| P1-1 | Shared Design System | 3 separate CSS files duplicate and diverge on tokens, buttons, badges, inputs, and headers | `ui.css` (new), `settings_server.py`, `app.*`, `dashboard.*`, `settings.*` | Extract shared `:root` + `[data-theme="dark"]` tokens and base primitives into `/ui.css` served by `settings_server.py` |
| P1-2 | Projects & Runs | Always-expanded `添加项目` form consumes >55% of sidebar height | `app.html`, `app.css`, `app.js` | Wrap `添加项目` in collapsible `<details class="add-proj">` (open automatically only when `projects.length === 0`) |
| P1-3 | Projects & Runs | Recent errors lack severity/code badges, timestamps, and log navigation; log header lacks copy action | `app.js`, `app.css`, `app.html` | Render structured error rows with code/level badge + concise hint + jump-to-job/copy action; add `复制` button in `.loghead` |
| P1-4 | Board | Task table embeds long error/rework text inside title cell; dependencies show raw IDs without status | `dashboard.js`, `dashboard.css` | Render dependency status pills (`✓`/`✕` against task map); keep inline error/rework compact in table while showing full context in `#taskDrawer` |
| P1-5 | Model Settings | 2-col agent grid leaves orphan 5th card (`reviewer`), lacks cross-agent comparison, and stretches vertically (`2330px`) | `settings.html`, `settings.css`, `settings.js` | Add compact `#agentCompare` overview table at top; make odd 5th card span cleanly; pair Routing+OpenCode and Defaults+Pruning side-by-side |

### P2 — Minor Refinements
| ID | Area | Problem | Target Files | Change |
|---|---|---|---|---|
| P2-1 | Projects & Runs | `开始前还需要` card splits `#flowCard` from Step ① | `app.js`, `app.css` | Style readiness problems as a compact top alert bar above/inside `.mid` |
| P2-2 | Model Settings | Hardcoded `#fff4c2` row highlight in `highlightProvider()` breaks dark mode | `settings.js`, `settings.css` | Replace inline `#fff4c2` with CSS class `.row-flash` backed by `--warn-soft` |
| P2-3 | All Pages | Inline `style="..."` attributes in HTML/JS bypass tokens | `app.html`, `dashboard.html`, `settings.html`, `*.js` | Move inline layout/color styles into semantic classes in `ui.css` and page CSS |

---

## Component & File Mapping

| Component / Surface | Developer A (Shared System) | Developer B (Pages) |
|---|---|---|
| Shared Tokens, Typography, Buttons, Inputs, Badges, Tables, Banners, Log Surface | `src/ai_dev_team/ui.css`, `src/ai_dev_team/settings_server.py` | Load `<link rel="stylesheet" href="/ui.css">` in `app.html`, `dashboard.html`, `settings.html` |
| Projects & Runs Shell & Workspace | — | `src/ai_dev_team/app.html`, `app.css`, `app.js` |
| Execution Board & Task Drawer | — | `src/ai_dev_team/dashboard.html`, `dashboard.css`, `dashboard.js` |
| Model Settings & Providers Matrix | — | `src/ai_dev_team/settings.html`, `settings.css`, `settings.js` |

## Verification Plan (Phase 8)
1. `uv run ruff check src tests`
2. `uv run pytest tests/test_settings_ui.py tests/test_ui_smoke.py tests/test_sse_route.py` (and full `uv run pytest` at final join)
3. Playwright visual QA script capturing `after/` screenshots in light & dark mode at `1440×900`, `1040×800`, and `390×844`, verifying zero console/page errors, zero horizontal overflow, visible Step ①–④ controls, interactive Board filter + Task Drawer, and unclipped Providers table.
4. Independent review by `code-reviewer` agent against `UI_CONTRACT.md` and `UI_OPTIMIZATION_PLAN.md`.
