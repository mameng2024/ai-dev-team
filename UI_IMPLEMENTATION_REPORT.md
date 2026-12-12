# AI Dev Team UI Redesign — Implementation Report

## Scope & Design References

Redesigned the AI Dev Team management console itself (vanilla HTML/CSS/JS; no new runtime dependencies). Existing orchestration logic, database schema, API endpoints, theme preference (`aidt.theme`), 3-tab shell, and single-SSE iframe behavior remain intact.

- **Stitch project:** `AI Dev Team Console`, project `10866203955202361479`
- **Stitch design system:** `2636096884409487580`
- **Stitch desktop screens:**
  - Projects & Runs — screen `06228dad2b8c4e9d992c45ac7369519f`, `2560×2048`
  - Board — screen `5cc50fab43d9481ca485c8690150af9f`, `2560×3220`
  - Model Settings — screen `de661176333e42aa9716b00714672575`, `2560×4974`
- Local Stitch references: [`design/stitch-ai-dev-team/README.md`](design/stitch-ai-dev-team/README.md) and three PNGs in `design/stitch-ai-dev-team/`.
- Before/after browser captures: `design/screenshots/before/` and `design/screenshots/after/` (all three pages in light/dark; Board also at 390px mobile).

Existing unrelated Stitch projects were not modified. A second Stitch metadata verification call hit Google’s per-user quota after the project/screens and local screenshots had already been created; references are documented from successful generation results.

## Implemented

- **Shared design system:** New token/component sheet `src/ai_dev_team/ui.css` served without token auth at `/ui.css`; unified light/dark surfaces, semantic status badges, controls, tables, banners, dependency chips, focus outlines. All three pages load it before page-specific styles.
- **Projects & Runs:** Balanced `250px / flexible / 380px` workspace; collapsible Add Project form; 4-agent horizontal pipeline with restrained active/blocked states; 2×2 lifecycle steps; classified errors, bounded history and logs, log copy action.
- **Board:** Complete six-category clickable status filters (counts include merged/closed and merge-queued work), task search, dependency status chips, blocked/failed highlighting, inline task inspector, visible observability tabs, mobile three-column status grid. Switching runs clears a stale selected-task filter. Embedded mode hides duplicate theme control.
- **Reported runtime fixes:** Planning completion now emits an SSE job-finished wakeup so Development controls refresh immediately. Developer complexity routes explicitly override the primary model; the desktop `simple` and `complex` routes now use `agnes/agnes-3.0-flash`. OpenCode prompts are saved at call start and retained on launch/execution failures.
- **Documentation:** `UI_AUDIT.md`, `UI_DESIGN_SPEC.md`, `UI_COMPONENTS.md`, `UI_OPTIMIZATION_PLAN.md`, `UI_CONTRACT.md`, and Stitch reference README.

## Independent Review

Reviewer confirmed and findings were fixed:
1. Stale task filter persisted when selecting a different run — `selectRun()` now clears `taskFilter`.
2. Embedded Board retained a duplicate theme selector — `body.embed .theme-select` now hides it.

Regression assertions cover both behaviors. Reviewer reported no additional findings.

## Verification

- `uv run ruff check src tests` — passed.
- `node --check` on `app.js`, `dashboard.js`, and `settings.js` — passed.
- Focused UI/API suite: `uv run pytest tests/test_settings_ui.py tests/test_ui_smoke.py tests/test_call_log.py tests/test_sse_route.py -v` — **43 passed**.
- Full verification: `uv run ruff check src tests`, `node --check src/ai_dev_team/app.js`, `node --check src/ai_dev_team/dashboard.js`, `node --check src/ai_dev_team/settings.js`, and `uv run pytest -q` — all checks passed; **270 tests passed**.
- Playwright browser verification: pages loaded at 320, 390, 768, 900, 1040, 1280, and 1440px with no page-level horizontal overflow; provider editor table did not clip at 1040px and above. Tested status filtering, selected task drawer, filtered call list, model call dialog/Escape, model picker/Escape, mobile filter grid, and light/dark page loads. No browser `pageerror` events.
- `/ui.css` returned HTTP 200 and `text/css` without token authentication.
- Final browser screenshots: [`design/screenshots/after/`](design/screenshots/after/).

## Known Boundaries

At very narrow widths the providers table intentionally remains horizontally scrollable within its bounded wrapper rather than forcing its six dense columns into unreadable compressed fields. No application business logic or server contracts were changed.
