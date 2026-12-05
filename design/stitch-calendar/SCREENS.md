# Stitch Screens Overview — Calendar Main Screen

- **Project ID:** `17791382520821104661`
- **Project Title:** `Calendar Main Screen`
- **Device Type:** `MOBILE` (`DESIGN` screens, `780px` rendered width / `390px` logical width)
- **Total Active Screens:** 8 (plus 1 hidden canvas instance `6038318a3bec4bbea422b3ff9a8fd9d1` at `y=905` not returned by `list_screens`)

> **Inspection Scope Note:** Based solely on lightweight Stitch MCP metadata (`get_project`, `list_screens`, `get_screen` on 1 screen, `list_design_systems`). Per-screen layout structure, primary UI components, and key interactive elements are marked **Unavailable** because full HTML and screenshot images were not downloaded.

## Screens

### 1. Calendar Main Screen (`aace75accae64b5da9587a3597c43e81`)
- **Purpose (by title):** Primary calendar landing screen (also set as project thumbnail).
- **Dimensions:** `780x2736` px (`390x1368` logical; extended/scrollable height)
- **Canvas Position:** `x=0, y=0`
- **Assets:** PNG screenshot (`f3f42b9773aa43e5ad40926672d567ea`), HTML (`061e20b2fb23456e9eb3f9212a7bcd82`)
- **Main Layout Structure / Primary UI Components / Key Interactive Elements:** Unavailable (not exposed in Stitch metadata).

### 2. Monthly Calendar View (`e54408b2eb3a47fda823e99268e5897a`)
- **Purpose (by title):** Monthly calendar view.
- **Dimensions:** `780x1768` px (`390x884` logical; standard mobile viewport)
- **Canvas Position:** `x=0, y=1853`
- **Assets:** PNG screenshot (`ee8ce38f6fc04649bc3c6b365bc34699`), HTML (`12513bd4f5b9443dbf5438bbdcffe98c`)
- **Main Layout Structure / Primary UI Components / Key Interactive Elements:** Unavailable (not exposed in Stitch metadata).

### 3. Upcoming Tasks List (Variant A) (`5e2f8e49ff9a4b40865524c080b912f3`)
- **Purpose (by title):** Upcoming tasks list view.
- **Dimensions:** `780x2106` px (`390x1053` logical; extended height)
- **Canvas Position:** `x=454, y=1853`
- **Assets:** PNG screenshot (`f393cf73324041f9a5a22a37ea47c8ad`), HTML (`9a75dd8f93824f80a71fffa8fe5da6f7`)
- **Main Layout Structure / Primary UI Components / Key Interactive Elements:** Unavailable (not exposed in Stitch metadata).

### 4. Upcoming Tasks List (Variant B) (`6cf43b93094341bc91928b02c6949a9a`)
- **Purpose (by title):** Upcoming tasks list view (taller variant).
- **Dimensions:** `780x2230` px (`390x1115` logical; extended height)
- **Canvas Position:** `x=0, y=2970`
- **Assets:** PNG screenshot (`c7317e15848046dc82b6d73fb7ba26f5`), HTML (`8e64ceaaf1eb49c988146a57b8487bfc`)
- **Main Layout Structure / Primary UI Components / Key Interactive Elements:** Unavailable (not exposed in Stitch metadata).

### 5. New Task Form (Variant A) (`59cfa240c481402ebad792f40cac44a3`)
- **Purpose (by title):** Task creation form.
- **Dimensions:** `780x1768` px (`390x884` logical; standard mobile viewport)
- **Canvas Position:** `x=0, y=4149`
- **Assets:** PNG screenshot (`1f654e1fd599480c9d663e23bdebdf01`), HTML (`9e7054478b1a43119f67ac6705da5c14`)
- **Main Layout Structure / Primary UI Components / Key Interactive Elements:** Unavailable (not exposed in Stitch metadata).

### 6. Add Subtasks (`07bab2ad69c240228eed7bd152f74f6c`)
- **Purpose (by title):** Adding subtasks to a task.
- **Dimensions:** `780x1768` px (`390x884` logical; standard mobile viewport)
- **Canvas Position:** `x=440, y=4149`
- **Assets:** PNG screenshot (`ba9b3a88b72e4ffb8c12546d3fd5b63a`), HTML (`bbc2b87b07d045b2acf3868c0b97f3fb`)
- **Main Layout Structure / Primary UI Components / Key Interactive Elements:** Unavailable (not exposed in Stitch metadata).

### 7. Assign & Share Task (`6adb2e2cf13c43598e4c3f7139b57d8b`)
- **Purpose (by title):** Assigning and sharing a task.
- **Dimensions:** `780x1768` px (`390x884` logical; standard mobile viewport)
- **Canvas Position:** `x=908, y=4149`
- **Assets:** PNG screenshot (`3d4855d139a540deb2786dfd21220199`), HTML (`83db8cedd4d64f1aa2873faba9d8d32f`)
- **Main Layout Structure / Primary UI Components / Key Interactive Elements:** Unavailable (not exposed in Stitch metadata).

### 8. New Task Form (Variant B) (`8ce9a578a38b46a0baaa3636796c102c`)
- **Purpose (by title):** Task creation form (slightly taller variant).
- **Dimensions:** `780x1780` px (logical dimensions omitted in `screenInstances`)
- **Canvas Position:** `x=0, y=5289`
- **Assets:** PNG screenshot (`ebdef0cb0d794446afc2e87c2d9d0381`), HTML (`745c8cd648434f078828aa5dbad19fd4`)
- **Main Layout Structure / Primary UI Components / Key Interactive Elements:** Unavailable (not exposed in Stitch metadata).

## Similarities & Differences

- **Shared traits:** All 8 screens are `MOBILE` / `DESIGN` screens at `780px` rendered width (`2x` scale of `390px`), inherit the project's single `designTheme`, and include both PNG screenshots and HTML exports.
- **Viewport vs. scrollable height:** 4 screens fit a standard `780x1768` (`390x884`) viewport; `New Task Form` (`8ce9a578...`) is `780x1780`; 3 screens (`Calendar Main Screen` at `2736px`, and both `Upcoming Tasks List` screens at `2106px` and `2230px`) have extended vertical heights.
- **Duplicate-titled screens:** `Upcoming Tasks List` (`5e2f8e49...` vs. `6cf43b93...`) and `New Task Form` (`59cfa240...` vs. `8ce9a578...`) each appear twice with different heights and canvas positions.
- **Canvas flow (`screenInstances`):** Arranged vertically in rows—main calendar (`y=0`), monthly/upcoming views (`y=1853`, `y=2970`), a 3-screen horizontal task-editing row (`y=4149`: `New Task Form` → `Add Subtasks` → `Assign & Share Task`), and a second `New Task Form` (`y=5289`).
