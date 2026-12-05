# AI Dev Team 架构升级实施报告（T001–T005）

> 状态日期：2026-12-01
> 基线：`feat/openrouter-presets`，包版本 `0.7.0`，SQLite schema `8 → 9`
> 约束遵守：最大并发仍为 2，最大返工仍为 3；未删除任何表或历史数据；迁移为增量式。

---

## 1. 交付状态总览

| 阶段 | 内容 | 状态 |
|---|---|---|
| T001 | Task Dependency Management | 已完成 / 已测试 |
| T002 | Git Baseline Management | 已完成 / 已测试 |
| T003 | Attempt Isolation and Retry Management | 已完成 / 已测试 |
| T004 | Pre-test Validation and Failure Classification | 已完成 / 已测试 |
| T005 | Independent Review and Integration Gates | 已完成 / 已测试 |
| 全量回归 | `uv run pytest -q` | 307 passed |
| Lint | `uv run ruff check src tests` | All checks passed |
| 真实 OpenCode / 真实模型 T026/T027 端到端 | OpenCode v2.4.3 + OpenRouter 模型 | 已通过 |

---

## 2. 数据库变更（v9，增量迁移）

文件：`src/ai_dev_team/db.py`

新增表：

- `task_attempts`：`id`、`task_id`、`attempt_no`、`base_commit`、`base_branch`、
  `base_integration_commit`、`dependency_commits_json`、`worktree_path`、`branch_name`、
  `reason`、`status`、`failure_type`、`final_commit`、`created_at`、`started_at`、`finished_at`；
  `UNIQUE(task_id, attempt_no)`。
- `integration_records`：`id`、`project_id`、`task_id`、`attempt_id`、`source_commit`、
  `integration_before`、`integration_after`、`merged_at`、`status`。

新增列（对旧库由 `MIGRATIONS_V2` / `_migrate_columns` 幂等添加）：

- `task_dependencies.dependency_type TEXT NOT NULL DEFAULT 'required'`
- `task_dependencies.created_at TEXT`
- `executions.attempt_id TEXT`
- `reviews.gate_json TEXT NOT NULL DEFAULT '{}'`

迁移安全性：

- 只新增表/可空列或带默认值列，不重建、不清空。
- 旧库升级后旧行保持可读；无法还原的历史 Attempt 不伪造 baseline。
- 迁移失败由 SQLite 事务回滚；`schema_version` 升到 9。
- v8 备份与回滚方式见 `docs/ARCHITECTURE_AUDIT.md` 第 8 节。

---

## 3. 新增模块

| 文件 | 职责 |
|---|---|
| `src/ai_dev_team/dependencies.py` | `DependencyManager`：ready 判定、阻塞解释、失败下游传播 |
| `src/ai_dev_team/baseline.py` | `GitBaselineManager` / `Baseline` / `BaselineReport`：完整 SHA、ancestry 校验、worktree 验证 |
| `src/ai_dev_team/attempts.py` | `AttemptManager` / `Attempt`：每次执行独立 Attempt、worktree、分支、失败记录、历史 |
| `src/ai_dev_team/failures.py` | `FailureType` 与执行/测试失败分类 |
| `src/ai_dev_team/pretest.py` | `PreTestValidator`：基线、测试 import、必需符号前置检查 |
| `src/ai_dev_team/gates.py` | `ReviewGate` / `IntegrationGate` / `IntegrationManager` / `git_state` |

## 4. 修改的现有模块

| 文件 | 变更 |
|---|---|
| `domain.py` | `TaskSpec.dependency_policy`、`dependency_types`；`Claim.attempt_id` |
| `db.py` | v9 schema 与迁移列 |
| `repository.py` | 依赖类型写入、optional 依赖不阻塞、下游失败事件、`merged_commit_of`、依赖查询方法 |
| `scheduler.py` | 可选 `attempt_manager`；每个 Developer 执行前创建 Attempt；BaselineError 不消耗返工 |
| `worktrees.py` | `ensure_attempt`、attempt 路径/分支、`commit_workspace`、`is_branch_merged`、`branch_exists` |
| `pipeline.py` | 测试前 `PreTestValidator`；失败分类；基线/依赖失败走 BLOCKED；Reviewer Git preflight；Attempt 状态同步 |
| `merger.py` | Attempt worktree/分支合并；IntegrationGate 门禁；`integration_records` 记录；保留 Attempt 证据 |
| `reviewer.py` | `preflight_git`：检查完整 base commit、冲突、越界未跟踪文件 |
| `store/reviews.py` | `fail_dependency`：TESTING → FAILED → BLOCKED，不消耗 Developer 返工 |
| `store/views.py` | `latest_review` |
| `cli.py` | run/review/merge 接入 AttemptManager、Attempt-aware pipeline 与 MergeQueue |

## 5. 关键行为

- **依赖**：required 依赖未 COMPLETED 时任务保持 PENDING，`claim_next` 不会领取；
  optional 依赖可配置为不阻塞；上游 FAILED/BLOCKED 时写 `DEPENDENCY_BLOCKED` 事件，
  下游保持 PENDING。
- **基线**：每个 Attempt 记录完整 40/64 位 SHA；`merge-base --is-ancestor` 证明依赖
  commit 在基线中；短 SHA、未知 commit、过期基线均被拒绝。
- **隔离**：每个 Attempt 使用 `_attempts/<task>/<attempt>` 独立 worktree 和
  `aidt/<project>/<task>/<attempt>` 唯一分支；旧 Attempt 不删除、不覆盖。
- **前置校验**：测试 import 的项目模块不存在时分类为 `baseline_error`，不进入
  “改业务代码”的返工；第三方缺失为 `dependency_error`；语法/符号/断言分别分类。
- **门禁**：IntegrationGate 检查依赖、测试、Reviewer PASS、完整基线、worktree、
  integration 目标、未解决冲突、越界未跟踪文件；不满足则 `MERGE_QUEUED → REWORK`。
- **集成记录**：每次成功合并写入 `integration_records` 与 `INTEGRATION_RECORDED` 事件。
- **配置**：`max_concurrency=2`、`max_retries=3` 未修改。

---

## 6. 测试报告

### 6.1 新增测试

| 文件 | 覆盖 |
|---|---|
| `tests/test_dependencies_manager.py` | 无/单/多依赖、optional、失败传播、重启恢复、依赖类型 |
| `tests/test_baseline.py` | 完整 SHA、依赖 commit ancestry、过期基线、短 SHA、错误分支/worktree |
| `tests/test_attempts.py` | Attempt 编号、独立 worktree/分支、旧文件保留、重启恢复、scheduler 集成 |
| `tests/test_pretest.py` | 通过、项目模块缺失、第三方缺失、语法错误、符号缺失、失败分类、不消耗返工 |
| `tests/test_gates.py` | ReviewGate 条件、IntegrationGate、git_state、integration_records |

### 6.2 回归结果

```
uv run pytest -q
307 passed in 96.74s

uv run ruff check src tests
All checks passed!
```

### 6.3 真实 T026/T027 端到端结果（2026-12-01）

环境：OpenCode `v2.4.3`，OpenRouter 模型，独立临时仓库与 SQLite。

| 证据 | 值 |
|---|---|
| T026 Attempt 1 base | `730b64e43e635f702e7c3a0f35dc01d1061b4236`（main 初始提交） |
| T026 合并后 integration | `b6911e06d92fb27c01655d7ddcec69d6d9d8575c` |
| T027 Attempt 1 base | `b6911e06d92fb27c01655d7ddcec69d6d9d8575c`（包含 T026） |
| T027 合并后 integration | `30e0c9c198d40f6f84abc69709f8779052f649b9` |
| main | 仍为 `730b64e`，不包含 `calc_demo.py` |
| tests | integration 上 `pytest`：7 passed |
| Review | T026 PASS 100；T027 PASS 100 |
| Attempt worktree | 两个独立 worktree / 分支均保留 |
| integration_records | 2 条 MERGED 记录 |

结论：T027 的基线确实等于 T026 合并后的 integration commit；依赖未完成时 T027 保持
PENDING；T026 完成后 T027 才启动；main 未被自动修改。

### 6.4 未验证 / 已知限制

- **尚未验证**：真实 macOS 桌面 App 的完整点击流程（本次用 CLI + 真实 OpenCode/模型）。
- **尚未验证**：v8 生产数据库的实际升级演练；迁移逻辑有单元覆盖，但未在用户真实
  `data/ai-dev-team.sqlite3` 上执行。
- **本次修复**：真实运行暴露了 ReviewPipeline 在 integration 分支尚未创建时使用分支名
  做 diff base 的问题；已改为使用 Attempt 的 `base_commit` 完整 SHA。
- **磁盘**：Attempt worktree 按设计保留为证据，长期运行需要独立的清理策略；
  当前没有自动删除旧 Attempt。
- **兼容**：旧的 task 级 worktree/分支接口保留；启用 Attempt 后新任务走 Attempt 路径，
  旧任务仍可读取。
- **UI**：本次未修改看板页面；Attempt/失败类型可通过数据库与事件读取，页面展示尚未接入。

---

## 7. 回滚

1. 代码：按阶段提交可独立回滚；新增模块可整体移除。
2. 数据库：恢复迁移前备份；v9 只增不删，旧代码可忽略新增表/列。
3. Git：旧 Attempt worktree/分支不删除；integration 合并失败自动 reset 到 before。
4. 若需临时关闭 Attempt 隔离：`DurableScheduler(attempt_manager=None)` 回到原有
   task 级 worktree 行为，不需要数据库回滚。
