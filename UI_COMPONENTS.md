# AI Dev Team — Shared Design System & Components (`UI_COMPONENTS.md`)

All shared tokens and reusable primitives live in a single shared stylesheet `src/ai_dev_team/ui.css` served at `/ui.css` and loaded before each page's layout stylesheet (`app.css`, `dashboard.css`, `settings.css`).

---

## 1. Design Tokens

### Color Palette (`:root` Light / `html[data-theme="dark"]` Dark)

| Token | Light | Dark | Purpose |
|---|---|---|---|
| `--bg` | `#f6f6f4` | `#0b0c0f` | Page canvas |
| `--card` / `--surface` | `#ffffff` | `#15171b` | Elevated card / panel surface |
| `--surface-2` | `#fafaf8` | `#111317` | Subtle nested surface / table header / locked step |
| `--surface-3` | `#f0f0ee` | `#23262d` | Muted chip / secondary tag background |
| `--ink` | `#1d1d1f` | `#f2f3f5` | Primary text |
| `--mute` | `#6e6e73` | `#9aa0aa` | Secondary / metadata text |
| `--line` | `#e3e3e0` | `#2a2e36` | Hairline 1px borders & dividers |
| `--line-strong` | `#c9c9c4` | `#444b57` | Hover borders / emphasized outlines |
| `--accent` | `#2f5bea` | `#7aa2ff` | Primary action, active focus, active agent |
| `--accent-soft` | `#eef1fd` | `#1b2740` | Selected row, active chip, accent badge bg |
| `--accent-ink` | `#2449c8` | `#a9c3ff` | Text inside `--accent-soft` |
| `--on-accent` | `#ffffff` | `#0b1020` | Text on `--accent` |
| `--ok` / `--green` | `#1f8a4c` | `#71d39a` | Success / Completed / Pass |
| `--ok-soft` | `#eaf7ef` | `#143522` | Success badge bg |
| `--warn` | `#b26a00` | `#ffd28a` | Warning / Running / Rework / Stale |
| `--warn-soft` | `#fff4df` | `#3a2b12` | Warning badge / banner bg |
| `--warn-line` | `#f0d7ae` | `#5c431c` | Warning banner border |
| `--err` / `--red` | `#c62828` | `#ff8a8a` | Error / Blocked / Failed |
| `--err-soft` | `#fdeeee` | `#3a1a1a` | Error badge bg |
| `--info` | `#0b7285` | `#8ee0f0` | Merge queued / Merged / Info |
| `--info-soft` | `#e9f6fb` | `#132f38` | Info badge bg |
| `--review` | `#6b3fd1` | `#cbb6ff` | Testing / Reviewing |
| `--review-soft` | `#f3eefd` | `#2b2140` | Testing / Reviewing badge bg |
| `--log-bg` | `#14161a` | `#0d0f13` | Monospace log viewport |
| `--log-ink` | `#e6e8ec` | `#e6e8ec` | Monospace log text |

### Typography Scale
- `--font-sans`: `-apple-system, BlinkMacSystemFont, "PingFang SC", "Inter", "Helvetica Neue", sans-serif`
- `--font-mono`: `ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace`
- `--text-xs`: `11px` (badges, table sub-labels, timestamps)
- `--text-sm`: `12px` (table headers, form labels, hints, compact controls)
- `--text-base`: `13.5px` (body copy, buttons, inputs, table cells)
- `--text-md`: `15px` (section headers `h2`, card titles)
- `--text-lg`: `16px` (top navigation brand `h1`)

### Spacing, Radius & Elevation
- Spacing scale: `--sp-1: 4px`, `--sp-2: 8px`, `--sp-3: 12px`, `--sp-4: 16px`, `--sp-5: 20px`, `--sp-6: 24px`
- Radius: `--r-sm: 6px` (chips, code tags), `--r-md: 8px` (buttons, inputs, rows), `--r-lg: 10px` (cards, panels, dialogs), `--r-pill: 999px` (status badges)
- Shadows: `--shadow-sm: 0 1px 2px rgba(0,0,0,.04)`, `--shadow-md: 0 8px 24px rgba(0,0,0,.14)` (overlays/dropdowns only; cards use 1px border instead of heavy shadows)

---

## 2. Reusable Components

1. **Navigation Shell (`.top`, `header.page-head`, `.tabs`)**:
   - Fixed `48px` height bar (`--card` / `--surface-2`), `1px` bottom border, unified `16px` title, pill-style segmented tab buttons (`.tabs button.on`), right-aligned status pill (`#ready`), compact theme selector (`.theme-select`), and quit action.
2. **Buttons (`.btn`, `button.btn`, `button.primary`, `button.danger`, `.btn-sm`)**:
   - Consistent `30px` default height (`6px 12px`), `24px` compact `.btn-sm` (`3px 9px`), `8px` radius, `1px` border, clear `:hover`, `:disabled`, and `:focus-visible` (`2px solid var(--accent)`).
3. **Form Controls (`input`, `select`, `textarea`, `label`)**:
   - Unified height (`32px`), `var(--card)` / `#101216` dark surface, `1px solid var(--line)`, `:focus-visible` ring (`0 0 0 2px var(--accent-soft)` + `--accent` border).
4. **Cards & Collapsible Panels (`.card`, `.card-head`, `.step-current`, `.step-locked`)**:
   - `10px` radius, `12px 14px` padding, `1px solid var(--line)`. Current workflow step receives a clean `1.5px` left/full `--accent` border without heavy glow; locked steps use subtle dashed border + `.lock-badge`.
5. **Status Badges & Pills (`.pill`, `.st`, `.dot`, `.dep-chip`)**:
   - Unified pill typography (`11px`, `600`, `2px 8px`), color + dot/icon text (never color alone).
   - Task statuses cover all 13 `TaskStatus` states (`PENDING`, `READY`, `ASSIGNED`, `RUNNING`, `TESTING`, `REVIEWING`, `REWORK`, `MERGE_QUEUED`, `MERGED`, `COMPLETED`, `BLOCKED`, `FAILED`, `CANCELLED`).
   - Dependency chips (`.dep-chip`): resolved dependencies show `✓` (`--ok-soft`), blocking/failed dependencies show `✕` (`--err-soft`), pending dependencies show neutral chip.
6. **Agent Pipeline Nodes (`.agent`, `.agent.thinking`, `.agent.blocked`)**:
   - Replaces rainbow `conic-gradient` spinner with restrained enterprise indicator:
     - **Idle**: `1px solid var(--line)`, muted dot.
     - **Active / Thinking**: `1.5px solid var(--accent)`, `--accent-soft` top indicator bar, pulsing `--accent` status dot, elapsed timer, full readable model badge, and current task title.
     - **Blocked / Error**: `1.5px solid var(--err)`, `--err-soft` subtle header tint, error badge.
7. **Tables (`.tablewrap`, `.data-table`)**:
   - Sticky first column (`#tableView`), `8px 10px` compact cell padding, crisp `1px` row dividers, clear hover (`--surface-2`) and selected (`--accent-soft`) row highlight, tabular numerals (`font-variant-numeric: tabular-nums`).
8. **Error & Warning Callouts (`.conn-banner`, `.alert-card`, `.err-row`, `.err-code`)**:
   - Structured error rows with severity/code pill (`JOB_FAIL`, `ERROR`, `WARN`), timestamp, concise summary, and expandable monospace tail / "查看日志" link.
9. **Log Panel (`.logcard`, `.loghead`, `pre.log-body`)**:
   - Dark terminal surface (`--log-bg` / `--log-ink`) in both themes, compact toolbar with job status pill, auto-scroll indicator, Copy button, and Stop button.
10. **Task Detail & Model Call Drawer/Panel (`.detail-drawer` + `#callBox`)**:
    - Clicking any task row/card opens a visible inline/side Task Inspector on the Board showing full error, rework history, dependency status, and filtered model calls right beside/below the table without forcing the user to discover a collapsed `<details>` at the bottom.
