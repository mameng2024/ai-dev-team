import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA_VERSION = 10

# Columns added after v0.1.0, applied to existing databases by `initialize()`.
MIGRATIONS_V2 = [
    ("tasks", "lease_owner", "TEXT"),
    ("tasks", "lease_expires_at", "REAL"),
    ("tasks", "lease_pid", "INTEGER"),
    ("tasks", "rework_notes_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("tasks", "last_error", "TEXT"),
    ("executions", "status", "TEXT NOT NULL DEFAULT 'ACTIVE'"),
    # v5: a model call is written when it starts (status RUNNING) and updated when it ends.
    ("model_calls", "finished_at", "TEXT"),
    # v6: explicit requirements survive planning and gate completion.
    ("plans", "contract_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("tasks", "owned_files_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("tasks", "required_symbols_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("tasks", "contract_refs_json", "TEXT NOT NULL DEFAULT '[]'"),
    # v7: runs are a first-class record; every write made by a job carries its id.
    ("plans", "run_id", "TEXT"),
    ("executions", "run_id", "TEXT"),
    ("model_calls", "run_id", "TEXT"),
    ("model_usage", "run_id", "TEXT"),
    ("events", "run_id", "TEXT"),
    ("acceptances", "run_id", "TEXT"),
    # v8: large model-call bodies are stored as gzip files; the row keeps a preview.
    ("model_calls", "payload_ref", "TEXT"),
    # v9: dependency typing; per-attempt Git baseline; integration/review evidence.
    ("task_dependencies", "dependency_type", "TEXT NOT NULL DEFAULT 'required'"),
    ("task_dependencies", "created_at", "TEXT"),
    ("executions", "attempt_id", "TEXT"),
    ("reviews", "gate_json", "TEXT NOT NULL DEFAULT '{}'"),
    # v10: per-task model override set by "retry with a different model".
    ("tasks", "model_override", "TEXT"),
    # v10.26: repeat-failure escalation — fingerprint of the last rework round.
    ("tasks", "last_failure_signature", "TEXT"),
    # v11 (schema 10): prompt-cache split of model-call input tokens (P1).
    ("model_calls", "cache_read_tokens", "INTEGER"),
    ("model_calls", "cache_write_tokens", "INTEGER"),
    ("model_usage", "cache_read_tokens", "INTEGER"),
    ("model_usage", "cache_write_tokens", "INTEGER"),
    # v10.39: per-task opt-in for the single-model fast lane.
    ("tasks", "fast_lane", "INTEGER NOT NULL DEFAULT 0"),
]

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    repo_path TEXT NOT NULL,
    default_branch TEXT NOT NULL DEFAULT 'main',
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS agents (
    id TEXT PRIMARY KEY,
    role TEXT NOT NULL,
    model_id TEXT,
    status TEXT NOT NULL DEFAULT 'IDLE',
    capabilities_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    acceptance_criteria_json TEXT NOT NULL DEFAULT '[]',
    required_capabilities_json TEXT NOT NULL DEFAULT '[]',
    owned_files_json TEXT NOT NULL DEFAULT '[]',
    required_symbols_json TEXT NOT NULL DEFAULT '[]',
    contract_refs_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'PENDING',
    priority INTEGER NOT NULL DEFAULT 5,
    assigned_worker TEXT REFERENCES agents(id),
    assigned_model TEXT,
    model_override TEXT,
    fast_lane INTEGER NOT NULL DEFAULT 0,
    retry_count INTEGER NOT NULL DEFAULT 0 CHECK(retry_count >= 0),
    max_retries INTEGER NOT NULL DEFAULT 3 CHECK(max_retries BETWEEN 0 AND 3),
    worktree_path TEXT,
    branch_name TEXT,
    commit_sha TEXT,
    lease_owner TEXT,
    lease_expires_at REAL,
    lease_pid INTEGER,
    rework_notes_json TEXT NOT NULL DEFAULT '[]',
    last_error TEXT,
    last_failure_signature TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS task_dependencies (
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    depends_on_task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    dependency_type TEXT NOT NULL DEFAULT 'required',
    created_at TEXT,
    PRIMARY KEY(task_id, depends_on_task_id),
    CHECK(task_id <> depends_on_task_id)
);

-- v9: one row per execution attempt. The task is long-lived; an attempt owns one
-- worktree, one branch and one immutable base commit.
CREATE TABLE IF NOT EXISTS task_attempts (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    attempt_no INTEGER NOT NULL CHECK(attempt_no >= 1),
    base_commit TEXT NOT NULL,
    base_branch TEXT NOT NULL,
    base_integration_commit TEXT NOT NULL,
    dependency_commits_json TEXT NOT NULL DEFAULT '[]',
    worktree_path TEXT,
    branch_name TEXT,
    reason TEXT,
    status TEXT NOT NULL DEFAULT 'CREATED'
        CHECK(status IN ('CREATED','RUNNING','TESTING','REVIEWING',
                         'SUCCEEDED','FAILED','ABANDONED')),
    failure_type TEXT,
    final_commit TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    started_at TEXT,
    finished_at TEXT,
    UNIQUE(task_id, attempt_no)
);
CREATE INDEX IF NOT EXISTS idx_attempts_task ON task_attempts(task_id, attempt_no);

-- v9: one explicit record per merge into the integration branch.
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

CREATE TABLE IF NOT EXISTS executions (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    attempt_id TEXT,
    run_id TEXT,
    worker_id TEXT NOT NULL REFERENCES agents(id),
    model_id TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    exit_code INTEGER,
    timed_out INTEGER NOT NULL DEFAULT 0,
    stdout_path TEXT,
    stderr_path TEXT,
    commit_sha TEXT,
    status TEXT NOT NULL DEFAULT 'ACTIVE'
        CHECK(status IN ('ACTIVE','SUCCEEDED','FAILED','ABANDONED'))
);

CREATE INDEX IF NOT EXISTS idx_exec_attempt ON executions(attempt_id);

CREATE TABLE IF NOT EXISTS reviews (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    execution_id TEXT REFERENCES executions(id),
    verdict TEXT NOT NULL CHECK(verdict IN ('PASS','REWORK','BLOCKED')),
    score INTEGER NOT NULL CHECK(score BETWEEN 0 AND 100),
    reviewer_model TEXT NOT NULL,
    findings_json TEXT NOT NULL DEFAULT '[]',
    required_fixes_json TEXT NOT NULL DEFAULT '[]',
    gate_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS artifacts (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    artifact_type TEXT NOT NULL,
    path TEXT,
    commit_sha TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS model_usage (
    id TEXT PRIMARY KEY,
    task_id TEXT REFERENCES tasks(id),
    run_id TEXT,
    model_id TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER,
    cache_write_tokens INTEGER,
    estimated_cost REAL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT,
    task_id TEXT,
    run_id TEXT,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_tasks_status_priority ON tasks(status, priority DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_id);
CREATE INDEX IF NOT EXISTS idx_exec_task ON executions(task_id);
CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_id);
CREATE INDEX IF NOT EXISTS idx_events_project ON events(project_id, id);
-- At most one ACTIVE execution per task and per worker (rule 2: single claim).
CREATE UNIQUE INDEX IF NOT EXISTS uq_exec_active_task
    ON executions(task_id) WHERE status = 'ACTIVE';
CREATE UNIQUE INDEX IF NOT EXISTS uq_exec_active_worker
    ON executions(worker_id) WHERE status = 'ACTIVE';
-- Rule 7: one merge artifact per task.
CREATE UNIQUE INDEX IF NOT EXISTS uq_merge_artifact
    ON artifacts(task_id) WHERE artifact_type = 'MERGE';

-- v3: the Manager's plan is kept for final acceptance; one row per acceptance step.
CREATE TABLE IF NOT EXISTS plans (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    run_id TEXT,
    request TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    task_ids_json TEXT NOT NULL DEFAULT '[]',
    contract_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- One editable plan draft per project, waiting for the user's approval.
CREATE TABLE IF NOT EXISTS plan_drafts (
    project_id TEXT PRIMARY KEY REFERENCES projects(id),
    request TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    specs_json TEXT NOT NULL DEFAULT '[]',
    contract_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS acceptances (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    plan_id TEXT REFERENCES plans(id),
    run_id TEXT,
    stage TEXT NOT NULL CHECK(stage IN ('MANAGER','HUMAN')),
    verdict TEXT NOT NULL CHECK(verdict IN ('READY_FOR_HUMAN','GAPS','APPROVED','REJECTED')),
    integration_sha TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_acceptances_project ON acceptances(project_id);

-- v7: one row per background job (plan/run/...), kept across restarts.
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    project_id TEXT REFERENCES projects(id),
    plan_id TEXT REFERENCES plans(id),
    kind TEXT NOT NULL,
    label TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    argv_json TEXT NOT NULL DEFAULT '[]',
    exit_code INTEGER,
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_project ON runs(project_id, started_at);
CREATE INDEX IF NOT EXISTS idx_runs_started ON runs(started_at);

-- Explicit run/task membership; never inferred from updated_at windows.
CREATE TABLE IF NOT EXISTS run_tasks (
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    added_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(run_id, task_id)
);
CREATE INDEX IF NOT EXISTS idx_run_tasks_task ON run_tasks(task_id);

CREATE INDEX IF NOT EXISTS idx_exec_run ON executions(run_id);
CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id);
CREATE INDEX IF NOT EXISTS idx_usage_run ON model_usage(run_id);

-- v4: every model call's input and output (LLM roles and OpenCode developers), for the board.
CREATE TABLE IF NOT EXISTS model_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT,
    task_id TEXT,
    run_id TEXT,
    role TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('llm','opencode','direct')),
    model TEXT,
    status TEXT NOT NULL,
    input_text TEXT NOT NULL DEFAULT '',
    output_text TEXT NOT NULL DEFAULT '',
    payload_ref TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER,
    cache_write_tokens INTEGER,
    duration_ms INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_calls_task ON model_calls(task_id);
CREATE INDEX IF NOT EXISTS idx_calls_project ON model_calls(project_id);
-- v5: calls still in progress (RUNNING) are read by the board's live team view.
CREATE INDEX IF NOT EXISTS idx_calls_status ON model_calls(status);
CREATE INDEX IF NOT EXISTS idx_calls_run ON model_calls(run_id);

CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);
"""


class Database:
    def __init__(self, path: Path):
        self.path = path

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            self._migrate_columns(conn)
            self._migrate_call_kind(conn)
            conn.executescript(SCHEMA)
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("DELETE FROM schema_version")
            conn.execute("INSERT INTO schema_version(version) VALUES(?)", (SCHEMA_VERSION,))

    @staticmethod
    def _migrate_call_kind(conn: sqlite3.Connection) -> None:
        """Schema 10: allow kind='direct' in model_calls (P2 direct executor).

        SQLite cannot alter a CHECK constraint, so a pre-v10 table is rebuilt:
        rename, recreate with the current definition, copy every column by
        name, drop. Runs after _migrate_columns, so the cache columns already
        exist on the old table and can be copied too. Idempotent: a table
        whose definition already names 'direct' is left alone.
        """
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='model_calls'"
        ).fetchone()
        if row is None or "'direct'" in (row[0] or ""):
            return
        cols = [r[1] for r in conn.execute("PRAGMA table_info(model_calls)")]
        collist = ", ".join(cols)
        create = next(stmt for stmt in SCHEMA.split(";")
                      if "CREATE TABLE IF NOT EXISTS model_calls" in stmt)
        create = create.replace("CREATE TABLE IF NOT EXISTS model_calls",
                                "CREATE TABLE model_calls")
        conn.execute("ALTER TABLE model_calls RENAME TO model_calls_pre_v10")
        conn.execute(create)
        conn.execute(f"INSERT INTO model_calls ({collist}) "
                     f"SELECT {collist} FROM model_calls_pre_v10")
        conn.execute("DROP TABLE model_calls_pre_v10")

    @staticmethod
    def _migrate_columns(conn: sqlite3.Connection) -> None:
        for table, column, ddl in MIGRATIONS_V2:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if not exists:
                continue
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            if column not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    @contextmanager
    def transaction(self):
        """Short write transaction taken with BEGIN IMMEDIATE (reserves the write lock
        up front, so check-then-update sequences cannot interleave between processes).
        Never await a model/API call while inside this block."""
        conn = sqlite3.connect(self.path, timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 10000")
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def counts(self) -> dict[str, int]:
        with self.connect() as conn:
            return {
                table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("projects", "tasks", "agents", "executions", "reviews")
            }
