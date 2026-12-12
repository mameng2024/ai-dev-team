# AI Dev Team 架构升级报告（第一阶段：总控架构分析）

> 本报告只做分析与设计，不修改代码、不修改数据库、不创建/删除 worktree、不切换分支、
> 不执行迁移、不启动开发任务。报告完成后等待批准，再按 T001 → T002 → T003 → T004 → T005
> 分阶段实施。
>
> 审计基线：仓库当前分支 `feat/openrouter-presets`，包版本 `0.7.0`，
> SQLite `SCHEMA_VERSION = 8`。本报告以真实代码为准，不假设设计文档中的表名和接口。

---

## 1. 当前架构说明

### 1.1 运行主线

```
CLI / 桌面 App
  └─ cli.run --opencode
       ├─ ModelRegistry（config/agents.yaml）
       ├─ WorktreeManager：每个 task 一个 worktree + 分支，集成分支独立 worktree
       ├─ DurableScheduler：SQLite 租约 + 原子 claim + 信号量并发
       ├─ OpenCodeExecutor：子进程执行 Developer
       ├─ ReviewPipeline：Tester → Reviewer preflight → Reviewer 模型
       └─ MergeQueue：串行 merge 到 integration → 集成后回归测试
```

规划主线由 `src/ai_dev_team/agents/planning.py` 的 LangGraph 完成：
Manager 产出 `ProjectPlan`，Architect 产出 `TaskGraph`，`validate_graph` 校验重复 key、
未知依赖、循环依赖、空验收标准与不安全路径，`to_task_specs` 生成 `TaskSpec`。

### 1.2 各模块的真实职责

| 模块 | 文件 | 实际职责 |
|---|---|---|
| Manager / Architect | `agents/planning.py`、`agents/prompts.py` | 生成计划与任务 DAG；依赖只来自模型输出，系统做合法性校验 |
| 任务状态机 | `domain.py`、`repository.py` | `TaskStatus` 13 个状态；`ALLOWED` 白名单；条件 UPDATE 防并发 |
| 依赖 | `db.py`、`repository.py` | `task_dependencies` 表；`find_cycle`；`create_tasks` 拒绝未知依赖/环；`promote_ready` 只放行依赖全部 `COMPLETED` 的任务 |
| 调度 | `scheduler.py` | `DurableScheduler`：信号量、`claim_next` 原子租约、心跳、重启恢复、`on_testing` 钩子 |
| 领取/执行记录 | `store/executions.py` | `claim_next` / `finish_execution` / 租约恢复；`executions` 表保存每次执行 |
| Worktree | `worktrees.py` | `~/.ai-dev-team/worktrees/<project>/<task-key>`；分支 `aidt/<project>/<task-key>`；从 integration 分支创建；同 task 复用已有 worktree |
| 测试门禁 | `tester.py` | 读取 `.ai-dev-team.yaml` 或自动探测；`scrubbed_env` 去除密钥；超时与输出尾部 |
| 契约校验 | `contract_verifier.py`、`contract.py` | 路径、符号可导入、改动范围、测试 import、既有函数不变；规划期审计 |
| Reviewer | `reviewer.py`、`pipeline.py` | 独立进程、只读输入；确定性 preflight 先于模型；模型结论只能被收紧 |
| 合并 | `merger.py` | 单锁串行；`--no-ff` 合入 integration；冲突/回归回退到 REWORK |
| 恢复 | `scheduler.py`、`pipeline.py`、`store/executions.py` | `recover_expired_leases`、`resume_stuck`、worktree 重建 |
| 持久化 | `db.py` + `store/*` | 见 1.3 |

### 1.3 当前 SQLite schema（v8）

现有表：`projects`、`agents`、`tasks`、`task_dependencies`、`executions`、`reviews`、
`artifacts`、`model_usage`、`events`、`plans`、`acceptances`、`runs`、`run_tasks`、
`model_calls`、`schema_version`。

与本升级直接相关的字段：

- `tasks`：`status`、`retry_count`、`max_retries`、`worktree_path`、`branch_name`、
  `commit_sha`、`lease_owner`、`lease_expires_at`、`lease_pid`、`rework_notes_json`、
  `last_error`。
- `task_dependencies(task_id, depends_on_task_id)`：复合主键、外键、`CHECK(task_id <> depends_on_task_id)`；
  **没有** `dependency_type`、`created_at`。
- `executions`：`id`、`task_id`、`run_id`、`worker_id`、`model_id`、`started_at`、
  `finished_at`、`exit_code`、`timed_out`、`stdout_path`、`stderr_path`、`commit_sha`、
  `status ∈ {ACTIVE, SUCCEEDED, FAILED, ABANDONED}`。
- `reviews`：`verdict ∈ {PASS, REWORK, BLOCKED}`、`score`、`findings_json`、
  `required_fixes_json`。
- `artifacts`：`CONTRACT_REPORT`、`TEST_REPORT`、`REGRESSION_REPORT`、`DIFF_STATS` 等证据。
- `events`：任务状态流转与规划/验收事件。

### 1.4 当前配置

`config.py` 的 `Defaults`：`max_retries=3`（schema 也有 `CHECK(max_retries BETWEEN 0 AND 3)`），
`max_concurrency=2`。预设可覆盖（`openrouter-free`、`zhipu-free` 为 1），
`effective_concurrency()` 取 `min(defaults, developer 数量, provider 上限)`。
升级不得改变这两个默认值。

---

## 2. 现有问题及证据

> 结论：当前系统已经具备“依赖表 + 状态机 + worktree + Reviewer + 串行合并”的骨架，
> 但缺少**每个 Attempt 的基线身份**、**基线祖先验证**、**测试前置校验与失败分类**，
> 以及把“基线错误”和“实现错误”区分开的返工策略。calc-demo 的 T026/T027 问题正是这几处缺口的组合。

| # | 问题 | 代码证据 | 影响 |
|---|---|---|---|
| P1 | 依赖只有“存在/不存在”，没有类型和策略 | `task_dependencies` 仅两列；`TaskSpec.dependencies: list[str]`；`_assert_deps_completed` 只查 `status <> 'COMPLETED'` | 无法表达“软依赖/接口依赖/测试依赖”，也无法在报告中解释为什么依赖 |
| P2 | 依赖失败只表现为下游一直 PENDING | `promote_ready` 只把满足条件的 PENDING 改 READY；失败上游进入 `BLOCKED`/`FAILED` 后没有专门事件通知 Manager 的下游 | 下游不会误启动（这一点是正确的），但缺少结构化失败传播与可读原因 |
| P3 | **没有记录每次执行的 base commit** | `tasks` 只有单个 `commit_sha`；`executions` 没有 `base_commit/base_branch/base_integration_commit`；`WorktreeManager.ensure_task()` 只传 `start_point=self.integration_branch` | 无法回答“T027 的 Attempt 1 究竟从哪个 commit 开始”。基线漂移后只能靠猜 |
| P4 | 同一 task 的 worktree/分支被复用，Retry 不隔离 | `worktrees.py` 的 `_ensure_locked`：`_healthy(path, branch)` 命中就原样返回；`branch_for(task_id)` 不含 attempt；`remove_task` 只按 task 处理 | 第一次 Attempt 的未提交文件、未跟踪文件、失败中间态会污染后续 Attempt；旧 Attempt 没有独立证据 |
| P5 | 基线可能过期而不被检测 | 已有 worktree 不会因 integration 前进而更新；`ensure_task` 复用旧 worktree；没有任何 ancestry 校验 | T027 若在 T026 合并前已创建 worktree/分支，之后仍从旧基线执行，`calc_demo` 不存在 |
| P6 | 测试前没有“代码与基线一致性”检查 | `pipeline.process()` 直接 `tester.run_checks(ws)`；`ContractVerifier` 只在测试失败之后、Reviewer preflight 中运行；且只检查任务声明的符号，不检查测试新引用的模块是否在基线中 | `ModuleNotFoundError: No module named 'calc_demo'` 被当成普通测试失败，进入“让 Developer 改业务代码”的错误返工 |
| P7 | 测试失败没有分类 | `Tester` 只返回 `TestReport(passed, commands, output_tail)`；`ReviewPipeline` 对任何失败统一 `fail_tests(... source="测试未通过")` | 实现错误、断言失败、依赖缺失、环境错误、基线错误无法区分，返工策略相同 |
| P8 | Reviewer 不检查 Git 基线与工作区状态 | `ReviewInput` 只有 task/contract/diff/test；`Reviewer.preflight` 只做契约校验；没有 base commit、未提交文件、未跟踪文件、依赖提交检查 | Reviewer 无法发现“代码本身对，但基线错”的情况 |
| P9 | Integration Gate 主要依赖状态机，不校验基线 | `_transition(MERGE_QUEUED)` 要求 contract 通过 + 最新 review PASS；`MergeQueue` 直接 `commit_task` 后 merge；没有检查 attempt 的 base 是否包含依赖成果、是否有未提交/未跟踪文件 | 极端情况下可把基于旧基线的成果合并进已前进的 integration，冲突/回归只能事后发现 |
| P10 | 并发槽位与重启恢复基本正确，但 Attempt 语义缺失 | `recover_expired_leases` 把任务退回 READY，`executions` 标记 ABANDONED；`resume_stuck` 续跑 TESTING/REVIEWING；但 `retry_count` 是“返工次数”，不是独立 Attempt 记录 | 重启后无法按 Attempt 还原 worktree/分支/基线；`tasks.worktree_path` 会被下一次执行覆盖 |

### 2.1 对 calc-demo 场景的代码级解释

1. T026 与 T027 若都从同一个旧 `aidt/<project>/integration` 创建分支，则 `base_commit` 相同。
2. T026 合并后 integration 前进，但 T027 的 worktree 若已存在，`_ensure_locked` 会**复用**它，
   不会把 HEAD 更新到新 integration。
3. T027 测试文件 `from calc_demo import ...` 引用的是 T026 的成果；系统没有在 Developer 之前
   检查“当前 HEAD 是否包含 T026 的 commit”，也没有把测试 import 的模块与基线文件对照。
4. 测试失败后 `fail_tests` 统一生成“测试未通过”返工说明，Developer 被要求改代码，
   而不是先修基线。这正是需要 T002 + T004 解决的问题。

### 2.2 已经正确、必须保留的行为

- `create_tasks` 的未知依赖/自依赖/循环检测；`validate_graph` 的 DAG 校验。
- `_assert_deps_completed`：依赖未 `COMPLETED` 时禁止进入 READY。
- 每任务独立 worktree + `aidt/` 分支；main 永不被自动 checkout/merge。
- Reviewer 独立进程、确定性 preflight 优先、guardrail 只能收紧结论。
- 串行 merge queue、`--no-ff`、冲突回退、集成后回归测试、失败 reset。
- 租约心跳、`recover_expired_leases`、`resume_stuck`、损坏 worktree 重建。
- 最大并发 2、最大返工 3、状态机白名单与条件 UPDATE。
- 所有写操作短事务、`BEGIN IMMEDIATE`、不跨模型调用持有事务。

---

## 3. 目标架构

### 3.1 模块与职责

```
Manager
  └─ Task Dependency Manager
       └─ Task Scheduler
            └─ Git Baseline Manager
                 └─ Attempt Manager
                      └─ 独立 Git Worktree
                           └─ Developer A / Developer B
                                └─ Pre-test Validator
                                     └─ Test Runner
                                          └─ Independent Reviewer
                                               └─ Integration Gate
                                                    └─ Integration Manager
```

| 模块 | 职责 | 不负责 |
|---|---|---|
| Task Dependency Manager | 依赖类型/策略、环检测、ready 判定、失败传播 | 不执行代码、不改 Git |
| Task Scheduler | 只调度 ready、并发上限、防重复 claim、重启恢复 | 不决定基线内容 |
| Git Baseline Manager | 解析并锁定 base commit、验证祖先关系、验证 worktree/branch、integration 前进后的重算 | 不执行 Developer |
| Attempt Manager | 每次执行一个独立 Attempt：worktree、分支、基线、状态、失败类型、历史 | 不合并到 integration |
| Pre-test Validator | 在跑测试前检查基线/模块/符号/配置 | 不修改业务代码、不删测试 |
| Test Runner | 原 `Tester`，执行项目测试并保留报告 | 不做失败归因 |
| Independent Reviewer | 需求、质量、测试真实性、基线一致性、工作区干净度 | 不直接改任务状态 |
| Integration Gate | 依赖、测试、Reviewer、Git 状态、目标、冲突六项硬检查 | 不绕过失败项 |
| Integration Manager | 串行合并、记录来源、更新 integration、通知下游重算 | 不直接改 main |

### 3.2 模块接口（建议新增，保持向后兼容）

```python
# baseline.py
@dataclass(frozen=True)
class Baseline:
    base_commit: str            # full SHA
    base_branch: str            # aidt/<project>/integration
    base_integration_commit: str
    dependency_commits: tuple[str, ...]

class GitBaselineManager:
    def resolve(self, task, project) -> Baseline: ...
    def verify(self, workspace: Path, baseline: Baseline) -> BaselineReport: ...
    def contains(self, workspace: Path, ancestor: str, descendant: str) -> bool: ...
    def recompute_after_integration(self, task_id: str) -> Baseline: ...

# attempts.py
class AttemptManager:
    def open(self, task, baseline: Baseline, reason: str | None) -> Attempt: ...
    def mark_running/finish/fail(self, attempt, ...): ...
    def worktree_for(self, attempt) -> Path: ...
    def history(self, task_id: str) -> list[Attempt]: ...

# pretest.py
class PreTestValidator:
    def validate(self, workspace: Path, task, baseline: Baseline) -> PreTestReport: ...

# failures.py
class FailureType(StrEnum):
    IMPLEMENTATION_ERROR = "implementation_error"
    TEST_ERROR = "test_error"
    DEPENDENCY_ERROR = "dependency_error"
    BASELINE_ERROR = "baseline_error"
    ENVIRONMENT_ERROR = "environment_error"
    REVIEWER_REJECTION = "reviewer_rejection"
    TIMEOUT = "timeout"
    PROVIDER_ERROR = "provider_error"

def classify_test_failure(report: TestReport, pretest: PreTestReport | None) -> FailureType: ...
```

接口原则：

- `GitBaselineManager` 只读 Git，返回结构化 `Baseline`/`BaselineReport`，不直接改任务。
- `AttemptManager` 是唯一创建 Attempt worktree/branch 的地方；调度器通过它拿 workspace。
- `PreTestValidator` 失败时**不启动 Developer**；返回可读报告，由调度器按 `FailureType` 决定。
- 现有 `WorktreeManager` 保留，内部增加 attempt 维度；旧 `path_for(task_id)` 继续可用（映射到最新 Attempt）。
- Reviewer 的 `ReviewInput` 增加 `attempt_id`、`base_commit`、`git_state`、`dependency_commits`，
  但保持 `TaskSpec`/`RequirementContract` 不变。

### 3.3 数据流

```
claim(task)
  → BaselineManager.resolve(task)                 # 完整 SHA + 依赖 commit
  → BaselineManager.verify(base)                  # ancestry / branch / worktree
  → AttemptManager.open(task, base)               # 新 worktree + 唯一分支
  → PreTestValidator.validate(worktree, base)     # 基线/导入/符号/配置
  → Developer
  → TestRunner
  → Reviewer preflight（含基线、未提交/未跟踪）
  → Reviewer 模型
  → Integration Gate（6 项）
  → MergeQueue（串行）
  → 记录 integration_after
  → 下游任务重算 baseline
```

### 3.4 状态流转

保留现有 `TaskStatus`，语义映射如下（不重命名，避免破坏 UI/CLI/测试）：

| 规范状态 | 现有状态 |
|---|---|
| pending | `PENDING` |
| blocked | `BLOCKED` |
| ready | `READY` |
| running | `ASSIGNED` → `RUNNING` |
| testing | `TESTING` |
| reviewing | `REVIEWING` |
| completed | `MERGE_QUEUED` → `MERGED` → `COMPLETED` |
| failed/cancelled | `FAILED` / `CANCELLED` |
| rework | `REWORK`（内部过渡，随后 READY/BLOCKED） |

Attempt 状态独立：`created → running → testing → reviewing → succeeded | failed | abandoned`。
任务状态由 Attempt 结果驱动，Attempt 不直接改任务状态。

### 3.5 异常处理

- `baseline_error` / `dependency_error`：不调用 Developer；任务回 `BLOCKED` 或 `PENDING`，
  发 `MANAGER_REPLAN`/`BASELINE_MISMATCH` 事件；不消耗 Developer 返工次数。
- `implementation_error`：进入正常 REWORK（受 max_retries=3 限制）。
- `test_error`：进入 REWORK，但说明中标记“断言/收集失败”，由 Manager 判断。
- `environment_error` / `provider_error` / `timeout`：按现有 `errors.py` 的 TRANSIENT/ENVIRONMENT
  策略重试，不消耗返工次数。
- `reviewer_rejection`：进入 REWORK，保留旧 Attempt。

### 3.6 Git 操作规则

1. 所有 commit 使用完整 40/64 位 SHA；数据库只存完整 SHA。
2. 任务分支从“已验证包含全部依赖成果的 integration commit”创建。
3. 创建 worktree 前验证 commit 存在、属于本仓库、分支未受保护。
4. 用 `git merge-base --is-ancestor` 验证依赖 commit 在基线中，不做字符串比较。
5. integration 前进时：未启动任务重算；运行中任务保持原 HEAD；已完成未集成任务报告基线差异。
6. 不自动删除旧 Attempt worktree；清理必须独立、带安全检查、有日志。
7. 不覆盖未提交文件/未跟踪文件；不执行 `reset --hard` 到用户分支。
8. 所有关键 Git 操作写 `events`/`artifacts`。

---

## 4. 数据库设计（最小增量迁移）

### 4.1 原则

- 只做**增量**：新增表、可空列或带默认值的列；不重建、不清空、不删除旧数据。
- 迁移幂等；`schema_version` 升到 9。
- 旧数据库升级后，旧 `executions` 仍可读；新表可为空。
- 迁移在 `Database.initialize()` 中先执行列迁移、再 `executescript(SCHEMA)`，沿用现有模式。

### 4.2 建议的 v9 变更

```sql
-- 1) 依赖类型与创建时间（保留旧复合主键与外键）
ALTER TABLE task_dependencies ADD COLUMN dependency_type TEXT NOT NULL DEFAULT 'required';
ALTER TABLE task_dependencies ADD COLUMN created_at TEXT;
-- 旧行 created_at 为 NULL，读取时视为未知；不回填假时间。

-- 2) Attempt 独立身份
CREATE TABLE IF NOT EXISTS task_attempts (
    id TEXT PRIMARY KEY,                       -- uuid
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    attempt_no INTEGER NOT NULL CHECK(attempt_no >= 1),
    base_commit TEXT NOT NULL,                 -- 完整 SHA
    base_branch TEXT NOT NULL,
    base_integration_commit TEXT NOT NULL,
    dependency_commits_json TEXT NOT NULL DEFAULT '[]',
    worktree_path TEXT,
    branch_name TEXT,
    reason TEXT,                               -- first_try / retry / rework / baseline_fix
    status TEXT NOT NULL DEFAULT 'CREATED'
        CHECK(status IN ('CREATED','RUNNING','TESTING','REVIEWING',
                         'SUCCEEDED','FAILED','ABANDONED')),
    failure_type TEXT,                         -- failures.FailureType
    final_commit TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    started_at TEXT,
    finished_at TEXT,
    UNIQUE(task_id, attempt_no)
);
CREATE INDEX IF NOT EXISTS idx_attempts_task ON task_attempts(task_id, attempt_no);

-- 3) 执行行关联 Attempt（可空，兼容旧数据）
ALTER TABLE executions ADD COLUMN attempt_id TEXT;
CREATE INDEX IF NOT EXISTS idx_exec_attempt ON executions(attempt_id);

-- 4) Reviewer/集成门禁证据（结构化 JSON，避免频繁加列）
ALTER TABLE reviews ADD COLUMN gate_json TEXT NOT NULL DEFAULT '{}';

-- 5) 集成本身作为一等记录（也可继续复用 artifacts，但独立表更易查询）
CREATE TABLE IF NOT EXISTS integration_records (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    task_id TEXT NOT NULL REFERENCES tasks(id),
    attempt_id TEXT REFERENCES task_attempts(id),
    source_commit TEXT NOT NULL,
    integration_before TEXT NOT NULL,
    integration_after TEXT NOT NULL,
    merged_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    status TEXT NOT NULL DEFAULT 'MERGED'
        CHECK(status IN ('MERGED','FAILED','REVERTED'))
);
CREATE INDEX IF NOT EXISTS idx_integration_project
    ON integration_records(project_id, merged_at);
```

可选（第二阶段再评估，不在 T001 一次做完）：

- `task_dependencies.dependency_policy`（`required` / `optional` / `interface` / `test`）。
- `tasks.execution_status` 物化列（当前 `status` 已足够，不建议重复存两份状态）。

### 4.3 迁移与回填

1. 读取 `PRAGMA table_info`，缺列才 `ALTER TABLE`（幂等）。
2. 新建 `task_attempts`；对每个非终态/历史 task，可用最近一条 `executions` 生成一条
   `attempt_no=retry_count+1` 的占位 Attempt，`base_commit` 无法还原时置为
   `base_integration_commit` 的当前值并写明 `reason='legacy_backfill'`；
   **不伪造历史基线**，报告中标为“未知/回填”。
3. `executions.attempt_id` 对能匹配的旧行回填，匹配不到保持 NULL。
4. 迁移后运行 `PRAGMA foreign_key_check` 与行数对比（迁移前后各表计数）。
5. 迁移失败自动回滚：整个迁移放在一个事务中；失败则 `ROLLBACK`，保留 v8。
6. 备份：迁移前复制数据库文件到 `data/backups/<name>-v8-<timestamp>.sqlite3`。

### 4.4 回滚

- 结构回滚：v9 只新增表/列，旧代码可忽略它们；恢复 v8 备份即可。
- 数据回滚：`task_attempts`、`integration_records` 可整表删除；新增列可保留（SQLite 删列代价高）。
- 应用回滚：保留 `SCHEMA_VERSION` 检查，旧版本代码遇到 v9 数据库时只读兼容，不执行破坏性操作。

---

## 5. 任务依赖 DAG 与五阶段计划

### 5.1 DAG

```
T001 Task Dependency Management
  → T002 Git Baseline Management
      → T003 Attempt Isolation and Retry Management
          → T004 Pre-test Validation and Failure Classification
              → T005 Independent Review and Integration Gates
```

**顺序论证**：T002 的 base commit 必须先于 T003 的 Attempt 记录；T003 的独立 worktree
必须先于 T004 的“按 Attempt 基线做前置校验”；T005 的 Reviewer/Integration Gate 需要
T002 的基线报告和 T004 的失败分类作为输入。现有代码没有要求不同顺序的结构性约束。
不建议并行 T001/T002：两者都要改 `create_tasks`/`claim_next` 路径，串行更安全。

### 5.2 T001 — Task Dependency Management（P0）

- 输入：现有 `task_dependencies`、`TaskSpec.dependencies`、`promote_ready`、`validate_graph`。
- 输出：依赖类型/策略、失败传播事件、依赖解释、重启恢复测试。
- 修改文件：`db.py`、`domain.py`、`repository.py`、`agents/planning.py`、`store/views.py`、`cli.py`（展示）。
- DB：`task_dependencies` 增加 `dependency_type`、`created_at`。
- 接口：`DependencyManager.ready_tasks()`、`DependencyManager.blocked_by(task_id)`、`propagate_failure(task_id)`。
- 测试：无依赖、单依赖、多依赖、上游失败、上游完成、循环、并行、并发上限 2、重启恢复。
- 验收：未满足依赖的任务绝不被 `claim_next` 领取；依赖失败有结构化事件；环检测覆盖新增路径。

### 5.3 T002 — Git Baseline Management（P0）

- 输入：`WorktreeManager`、`ensure_task`、integration 分支、`plans`/`executions`。
- 输出：`Baseline` 解析与验证、完整 SHA 记录、integration 前进后的重算、基线报告。
- 修改文件：新增 `baseline.py`；`worktrees.py`、`store/executions.py`、`scheduler.py`、`pipeline.py`。
- DB：`task_attempts` 的基线列（或先加 `executions.base_commit` 等列作为过渡）。
- 接口：`resolve/verify/contains/recompute_after_integration`。
- 测试：正确基线、过期基线、缺失依赖 commit、无效 commit、错误分支、错误 worktree、
  多任务并行、integration 更新、Attempt 基线追踪。
- 验收：能准确回答每个 task/attempt 的起始 commit，并用 ancestry 证明依赖包含在内。

### 5.4 T003 — Attempt Isolation and Retry Management（P0）

- 输入：T002 的 baseline、现有 `retry_count`/`executions`。
- 输出：`task_attempts` 生命周期、每次 Attempt 独立 worktree/分支、旧 Attempt 证据保留。
- 修改文件：新增 `attempts.py`；`worktrees.py`、`scheduler.py`、`store/executions.py`、`merger.py`。
- DB：`task_attempts` 全表、`executions.attempt_id`。
- 接口：`AttemptManager.open/mark_running/finish/fail/history`。
- 目录：`.ai-dev-team/worktrees/{project}/{task_id}/{attempt_id}/`（或沿用
  `~/.ai-dev-team/worktrees`，但**必须包含 attempt 维度**）；分支
  `aidt/{project}/{task_id}/{attempt_id}`。
- 测试：Retry 新 worktree、分支唯一、文件不覆盖、未跟踪文件保留、失败分类、
  max_retries 仍为 3、重启后记录完整。
- 验收：任何 Retry 都不污染/覆盖旧 Attempt；旧 commit、未提交文件、未跟踪文件、报告保留。

### 5.5 T004 — Pre-test Validation and Failure Classification（P1）

- 输入：T002 基线、T003 Attempt、`Tester`、`ContractVerifier`。
- 输出：测试前校验报告、失败分类、按类型分派的处理策略。
- 修改文件：新增 `pretest.py`、`failures.py`；`pipeline.py`、`tester.py`、`store/reviews.py`。
- DB：`task_attempts.failure_type`；`artifacts` 增加 `PRETEST_REPORT`。
- 接口：`PreTestValidator.validate()`、`classify_test_failure()`。
- 检查：测试 import 的模块存在、符号存在、包结构、测试配置、worktree 正确、依赖满足、基线正确。
- 测试：为 ImportError、ModuleNotFoundError、Missing symbol、Assertion failure、Syntax error、
  依赖缺失、环境错误、基线不匹配、配置错误分别建场景；用模拟 Git 仓库测基线问题。
- 验收：测试收集失败、业务断言失败、基线不匹配可区分；**禁止**删测试、跳过测试、伪造通过、
  用改业务代码掩盖基线错误。

### 5.6 T005 — Independent Review and Integration Gates（P1）

- 输入：T001–T004 的依赖、基线、Attempt、失败分类。
- 输出：Reviewer 基线/工作区检查、Integration Gate 六项硬检查、集成记录与下游通知。
- 修改文件：`reviewer.py`、`pipeline.py`、`merger.py`、`store/reviews.py`、`repository.py`。
- DB：`reviews.gate_json`、`integration_records`。
- 接口：`ReviewGate.evaluate()`、`IntegrationGate.evaluate()`、`IntegrationManager.record()`。
- 审核状态：`approved` / `changes_requested` / `blocked` / `rejected`，映射到现有
  `PASS` / `REWORK` / `BLOCKED`（`blocked` 表示条件不足，不算代码质量失败）。
- 测试：正常审核集成、Reviewer 拒绝、基线错误、测试通过但有未提交文件、多任务连续集成、
  integration 更新、下游重算。
- 验收：任何未通过必要门禁的任务不能自动进入 integration。

### 5.7 每阶段执行规则

每阶段：Developer 提交 → 自动测试 → 独立 Reviewer → 返工 → 通过 → integration → 更新基线 → 下一阶段。
不得把多个阶段混在一个不可追溯提交中；建议提交信息 `aidt: implement <stage>`。

---

## 6. 测试方案

### 6.1 单元测试

- 依赖：环、未知依赖、失败传播、ready 判定、并发上限。
- 基线：ancestry、无效 SHA、错误分支、integration 前进。
- Attempt：编号、worktree/分支唯一、旧证据保留、max_retries。
- 前置校验：import/符号/包结构/配置/基线九类。
- Reviewer/Gate：六项门禁逐项失败。

### 6.2 集成测试

用临时 Git 仓库 + 假 OpenCode（沿用 `tests/fakes`）：

1. T026 新增 `calc_demo.py`，T027 依赖它；T027 在 T026 合并前不得执行。
2. T026 合并后 integration 前进，T027 新 Attempt 的 base 包含 T026 commit。
3. 人为制造旧基线 worktree，验证被拒绝并分类为 `baseline_error`。
4. Retry 两次，验证两个 worktree/分支/commit 均保留。
5. 并行两个无依赖任务，峰值并发 ≤ 2，工作区不互相污染。

### 6.3 端到端验收

覆盖文档第七部分场景一至七：上游/下游、上游失败、Retry 隔离、基线不一致、并行任务、
Reviewer 拒绝、系统重启恢复。

### 6.4 迁移测试

- 用 v8 数据库 fixture 升级到 v9，断言行数不变、外键通过、旧任务可读。
- 迁移失败注入，断言回滚且数据库仍为 v8。

### 6.5 当前测试状态

本次审计未运行完整测试（按第一阶段“只分析”约束）。实施阶段开始前应先记录
`uv run pytest -q` 的基线结果；任何新增测试都必须与旧测试一起通过。

---

## 7. 风险分析

| 风险 | 说明 | 缓解 |
|---|---|---|
| 与现有 worktree 路径/分支不兼容 | 旧任务 worktree 无 attempt 目录 | 保留旧路径只读；新 Attempt 用新路径；提供 legacy 映射 |
| 状态机被新状态破坏 | UI/CLI/测试依赖 13 个状态 | 不新增任务状态，Attempt 状态独立 |
| 迁移丢数据 | SQLite ALTER 失败/并发写 | 事务 + 备份 + 行数校验 + 回滚 |
| 基线验证误判 | integration 分支被手动改动 | ancestry 只读校验；失败给可读报告，不自动 reset |
| Retry 磁盘膨胀 | 每次 Attempt 一个 worktree | 独立清理命令 + 保留策略；默认不自动删 |
| 并发/租约回归 | 改 claim 路径 | 保留现有原子 claim；新增字段可空；并发测试 |
| Reviewer 独立性被削弱 | 传入更多上下文 | 只传结构化证据，不传 Developer 私有输出 |
| 用户配置被改 | max_concurrency/max_retries | 明确不改默认值；UI 只读展示 |

---

## 8. 回滚方案

1. **代码**：每阶段独立提交/分支；回滚到上一阶段 commit。
2. **数据库**：迁移前备份 `data/backups/*-v8-*.sqlite3`；v9 只增不删，旧代码可忽略；
   必要时恢复备份。
3. **Git**：不删除旧 worktree/分支；新 Attempt 独立，回滚不影响旧证据；
   integration 合并失败自动 reset 到 before。
4. **配置**：不改 `max_concurrency=2`、`max_retries=3`；如必须改，先经用户批准并记录。
5. **运行中任务**：升级前先停止新调度；运行中任务完成当前 Attempt 后再切换；
   不自动修改其 HEAD。

---

## 9. 交付清单（本阶段）

- [x] 当前架构说明
- [x] 现有问题及证据
- [x] 目标架构
- [x] 数据库设计（增量迁移）
- [x] 模块接口设计
- [x] 任务依赖 DAG
- [x] 五阶段开发计划
- [x] 测试方案
- [x] 风险分析
- [x] 回滚方案
- [ ] 代码修改（按约束，本阶段不做）
- [ ] 数据库迁移（按约束，本阶段不做）
- [ ] worktree/分支操作（按约束，本阶段不做）

**下一步**：等待批准后从 T001 开始。T001 只做依赖管理与迁移，不触碰 worktree、不执行合并。
