"""Live team view: who is thinking right now and which handoffs just happened.

Read-only and cheap (a few indexed queries), so the page can poll it every ~1.5 s.

- A role is *thinking* while one of its model calls is RUNNING in ``model_calls``
  (written at call start by LiteLLMClient / the scheduler / the review pipeline). A RUNNING
  row older than ``TaskRepository.STALE_RUNNING_S`` belongs to a process that died and is
  ignored.
- An edge is *active* when its handoff happened within the last ``window_s`` seconds
  (task transitions and plan/acceptance events in ``events``), or while the receiving
  role is working on that handoff (Architect planning, Reviewer reviewing).
- Each role also carries ``last_done`` (its most recent finished call: when, which
  task, how long, which outcome) and each edge its ``last_at``, so a stage that ran
  while nobody was watching still shows where the flow got to. All of it is derived
  from the database on every poll — nothing is kept in the page.

All Developer agents (developer-a, developer-b, ...) collapse into one ``developer``
role block for edges and the overview strip, and are additionally listed one by one
in ``developers`` (configured roster enriched with live state) so the page can draw
one box per Developer.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from .llm_errors import summarize_llm_error
from .repository import TaskRepository

ROLES = ("manager", "architect", "developer", "reviewer")

# (from, to, label shown on the line)
EDGES = (
    ("manager", "architect", "规划"),
    ("architect", "developer", "分配任务"),
    ("developer", "reviewer", "送审"),
    ("reviewer", "developer", "返工"),
    ("reviewer", "manager", "通过/验收"),
)

WINDOW_S = 8
ACCEPTANCE_STALE_S = 3600   # a STARTED with no ENDED this old belongs to a dead process

# Task transitions (target status) that are a handoff along an edge.
TRANSITION_EDGE = {
    "READY": ("architect", "developer"),
    "ASSIGNED": ("architect", "developer"),
    "TESTING": ("developer", "reviewer"),
    "REVIEWING": ("developer", "reviewer"),
    "REWORK": ("reviewer", "developer"),
    "MERGE_QUEUED": ("reviewer", "manager"),
    "COMPLETED": ("reviewer", "manager"),
}
EVENT_EDGE = {
    "PLAN_SAVED": ("architect", "developer"),
    "TASK_CREATED": ("architect", "developer"),
    "MANAGER_REPLAN": ("reviewer", "manager"),
    "ACCEPTANCE_MANAGER": ("reviewer", "manager"),
}


def role_of(agent_id: str | None, kind: str | None, role_map: dict[str, str]) -> str | None:
    """Agent id (as written in model_calls.role) -> one of ROLES."""
    if kind == "opencode":
        return "developer"
    rid = (agent_id or "").lower()
    if rid in role_map:
        return role_map[rid]
    for r in ROLES:
        if rid.startswith(r):
            return r
    return None


STAGE_LABELS = {
    "manager": "经理",
    "architect": "架构师",
    "developer": "开发",
    "reviewer": "审核",
}


def _short_task_id(task_id: str) -> str:
    return task_id.split(":")[-1]


def _blocked_tasks(conn: sqlite3.Connection, project_id: str | None,
                   role_map: dict[str, str], dev_ids: set[str]) -> list[dict]:
    """BLOCKED/FAILED tasks: reason + the stage they are stuck at.

    Reason mirrors the issues page: an unmerged dependency wins over
    last_error ("等依赖合并：T1"), otherwise last_error, otherwise the
    status itself. The stage comes from the task's newest model call
    (a Developer call is pinned to the exact agent id when it matches the
    roster); with no call at all there is no stage — it is never guessed
    from the reason text.
    """
    if project_id:
        where, params = ("WHERE t.project_id=? AND t.status IN ('BLOCKED','FAILED')",
                         (project_id,))
    else:
        where, params = ("WHERE t.status IN ('BLOCKED','FAILED')", ())
    rows = [dict(r) for r in conn.execute(
        f"""SELECT t.id, t.title, t.status, t.last_error,
                   (SELECT group_concat(depends_on_task_id, ', ')
                    FROM task_dependencies d WHERE d.task_id=t.id) AS depends_on
            FROM tasks t {where} ORDER BY t.updated_at, t.created_at""", params)]
    merged = {r[0] for r in conn.execute(
        "SELECT DISTINCT task_id FROM artifacts WHERE artifact_type='MERGE'")}
    existing = {r[0] for r in conn.execute("SELECT id FROM tasks")}
    out: list[dict] = []
    for row in rows:
        deps = [d.strip() for d in (row["depends_on"] or "").split(",") if d.strip()]
        unmet = [d for d in deps if d in existing and d not in merged]
        if unmet:
            out.append({"id": row["id"], "title": row["title"], "status": row["status"],
                        "reason": "等依赖合并：" + ", ".join(_short_task_id(d) for d in unmet),
                        "stage": "等依赖合并", "stage_role": None})
            continue
        call = conn.execute(
            "SELECT role, kind FROM model_calls WHERE task_id=? ORDER BY id DESC LIMIT 1",
            (row["id"],)).fetchone()
        stage = stage_role = None
        if call is not None:
            role = role_of(call["role"], call["kind"], role_map)
            if role is not None:
                stage = STAGE_LABELS[role]
                if role == "developer":
                    raw = (call["role"] or "").lower()
                    if raw in dev_ids:
                        stage_role = raw
                    elif len(dev_ids) == 1:
                        stage_role = next(iter(dev_ids))
                else:
                    stage_role = role
        out.append({"id": row["id"], "title": row["title"], "status": row["status"],
                    "reason": row["last_error"] or row["status"],
                    "stage": stage, "stage_role": stage_role})
    return out


def _acceptance_windows(events: list[dict]) -> list[tuple[str, str | None]]:
    """(start, end) created_at pairs of Manager acceptance runs; end None = running."""
    out: list[tuple[str, str | None]] = []
    end: str | None = None
    for e in events:  # newest first
        if e["event_type"] == "ACCEPTANCE_ENDED":
            end = e["created_at"]
        elif e["event_type"] == "ACCEPTANCE_STARTED":
            out.append((e["created_at"], end))
            end = None
    return out


def _in_windows(ts: str | None, windows: list[tuple[str, str | None]]) -> bool:
    return bool(ts) and any(s <= ts and (e is None or ts <= e) for s, e in windows)


def _iso(ts: str | None) -> str | None:
    """SQLite CURRENT_TIMESTAMP (UTC, 'YYYY-MM-DD HH:MM:SS') -> ISO 8601 with Z."""
    return ts.replace(" ", "T") + "Z" if ts else None


def empty_flow(note: str | None = None) -> dict:
    out = {"window_s": WINDOW_S,
           "roles": {r: {"thinking": False, "model": None, "task_id": None,
                         "task_title": None, "since": None,
                         "elapsed_s": None, "last_done": None,
                         "usage": None} for r in ROLES},
           "edges": [{"from": f, "to": t, "label": lbl, "active": False, "last_at": None,
                      "age_s": None} for f, t, lbl in EDGES],
           "blocked": []}
    out["roles"]["developer"].update(count=0, active=[])
    out["developers"] = []
    if note:
        out["note"] = note
    return out


def flow_state(db_path: Path | str | None, project_id: str | None = None,
               role_map: dict[str, str] | None = None,
               configured: dict[str, str] | None = None,
               developers: list[dict] | None = None,
               window_s: int = WINDOW_S) -> dict:
    """role_map: agent id -> role (from the model config); configured: role -> model,
    shown for a role that has not called a model yet; developers: the configured
    Developer roster ({id, name, provider, model, executor}), enriched in-place
    below with live thinking / last_done state per Developer."""
    role_map = {k.lower(): v for k, v in (role_map or {}).items()}
    out = empty_flow()
    out["window_s"] = window_s
    roles = out["roles"]
    for r, m in (configured or {}).items():
        if r in roles:
            roles[r]["model"] = m
    roster = developers
    if roster is None:
        roster = [{"id": aid, "name": "", "provider": "", "model": None,
                   "executor": ""} for aid, r in role_map.items() if r == "developer"]
    devs_out = [{"id": d["id"], "name": d.get("name") or "",
                 "provider": d.get("provider") or "",
                 "model": d.get("model"), "executor": d.get("executor") or "",
                 "reasoning": d.get("reasoning") or "",
                 "thinking": False, "task_id": None, "task_title": None,
                 "since": None, "elapsed_s": None, "last_done": None,
                 "usage": None}
                for d in roster]
    out["developers"] = devs_out
    if db_path is None or not Path(db_path).exists():
        out["note"] = "database not initialised"
        return out
    conn = sqlite3.connect(db_path, timeout=2.0)  # reads only
    conn.row_factory = sqlite3.Row
    try:
        running, recent, events, usage_rows, retry_counts = _read(conn, project_id)
        blocked = _blocked_tasks(conn, project_id, role_map,
                                 {d["id"].lower() for d in devs_out})
    except sqlite3.OperationalError:  # database from before v0.7 (no call log yet)
        return out
    finally:
        conn.close()
    out["blocked"] = blocked

    # Last model used per role (shown when idle).
    for c in reversed(recent):
        r = role_of(c["role"], c["kind"], role_map)
        if r and c["model"]:
            roles[r]["model"] = c["model"]

    # Last finished call per role: the persistent "what happened last" an idle
    # role keeps showing (when it finished, on which task, how long it took).
    # Derived from model_calls on every poll, so it survives page reloads and
    # app restarts; ``recent`` is newest first, so the first hit per role wins.
    # A failed call also carries a human-readable one-liner (model, HTTP
    # status, reset window, next action) so the role card can say what went
    # wrong instead of reading as idle (v10.43).
    for c in recent:
        r = role_of(c["role"], c["kind"], role_map)
        if r and roles[r]["last_done"] is None and c["finished_at"]:
            roles[r]["last_done"] = {
                "status": c["status"], "model": c["model"],
                "task_id": c["task_id"], "task_title": c["task_title"],
                "finished_at": _iso(c["finished_at"]),
                "age_s": (None if c["finished_age_s"] is None
                          else max(0, int(c["finished_age_s"]))),
                "duration_ms": c["duration_ms"],
                "error_summary": (summarize_llm_error(c.get("error_text") or "",
                                                       c.get("model"))
                                  if c["status"] in ("FAILED", "ERROR") else None),
            }

    # Thinking: RUNNING calls that are not stale. ``retries`` is how many
    # transient retries the current call has already burned (model_usage
    # rows with status RETRY written after the call started); it is only
    # attached when > 0, so a call that never retried shows elapsed time
    # alone (v10.43).
    stale = TaskRepository.STALE_RUNNING_S
    devs: list[dict] = []
    for c in running:  # oldest first
        if c["age_s"] > stale.get(c["kind"], 900):
            continue
        r = role_of(c["role"], c["kind"], role_map)
        if r is None:
            continue
        info = {"id": c["role"], "model": c["model"], "task_id": c["task_id"],
                "task_title": c["task_title"], "since": _iso(c["created_at"]),
                "elapsed_s": max(0, int(c["age_s"]))}
        n_retries = retry_counts.get(c["call_id"], 0)
        if n_retries:
            info["retries"] = n_retries
        if r == "developer":
            devs.append(info)
        if not roles[r]["thinking"]:
            upd = {"thinking": True, "model": c["model"] or roles[r]["model"],
                   "task_id": c["task_id"], "task_title": c["task_title"],
                   "since": info["since"], "elapsed_s": info["elapsed_s"]}
            if n_retries:
                upd["retries"] = n_retries
            roles[r].update(upd)
    roles["developer"].update(count=len(devs), active=devs)

    # Per-Developer enrichment: attribute calls by exact agent id (the value
    # model_calls.role carries). With a single configured Developer, every
    # developer call belongs to it.
    by_id = {d["id"].lower(): d for d in devs_out}
    sole = devs_out[0] if len(devs_out) == 1 else None

    def owner(c):
        d = by_id.get((c["role"] or "").lower())
        if d is not None:
            return d
        if sole is not None and role_of(c["role"], c["kind"], role_map) == "developer":
            return sole
        return None

    for c in recent:  # newest first: the first hit per Developer wins
        d = owner(c)
        if d is None:
            continue
        if d["last_done"] is None and c["finished_at"]:
            d["last_done"] = {
                "status": c["status"], "model": c["model"],
                "task_id": c["task_id"], "task_title": c["task_title"],
                "finished_at": _iso(c["finished_at"]),
                "age_s": (None if c["finished_age_s"] is None
                          else max(0, int(c["finished_age_s"]))),
                "duration_ms": c["duration_ms"],
                "error_summary": (summarize_llm_error(c.get("error_text") or "",
                                                       c.get("model"))
                                  if c["status"] in ("FAILED", "ERROR") else None),
            }
        if not d.get("_used_model") and c["model"]:
            d["model"] = c["model"]
            d["_used_model"] = True
    for c in running:  # oldest first
        if c["age_s"] > stale.get(c["kind"], 900):
            continue
        d = owner(c)
        if d is not None and not d["thinking"]:
            upd = {"thinking": True, "model": c["model"] or d["model"],
                   "task_id": c["task_id"], "task_title": c["task_title"],
                   "since": _iso(c["created_at"]),
                   "elapsed_s": max(0, int(c["age_s"]))}
            n_retries = retry_counts.get(c["call_id"], 0)
            if n_retries:
                upd["retries"] = n_retries
            d.update(upd)
    for d in devs_out:
        d.pop("_used_model", None)

    # Usage rollup per role and per Developer: this run (the newest run_id in
    # the project) and all time.  A finished call with 0/0 tokens is unmetered
    # (its executor reported no usage) — counted separately so the UI can say
    # so instead of showing a misleading $0.
    latest_run = recent[0]["run_id"] if recent else None

    def _blank_usage():
        return {"run_tokens": 0, "total_tokens": 0, "run_unmetered": 0,
                "total_unmetered": 0, "run_parts": []}

    role_usage = {r: _blank_usage() for r in ROLES}
    dev_usage = {d["id"]: _blank_usage() for d in devs_out}
    for u in usage_rows:
        targets = []
        r = role_of(u["role"], u["kind"], role_map)
        if r:
            targets.append(role_usage[r])
        d = owner(u)
        if d is not None:
            targets.append(dev_usage[d["id"]])
        for t in targets:
            t["total_tokens"] += (u["in_t"] or 0) + (u["out_t"] or 0)
            t["total_unmetered"] += u["unmetered"] or 0
            if latest_run is not None and u["run_id"] == latest_run:
                t["run_tokens"] += (u["in_t"] or 0) + (u["out_t"] or 0)
                t["run_unmetered"] += u["unmetered"] or 0
                t["run_parts"].append({"model": u["model"],
                                       "input_tokens": u["in_t"] or 0,
                                       "output_tokens": u["out_t"] or 0})
    for r in ROLES:
        roles[r]["usage"] = role_usage[r]
    for d in devs_out:
        d["usage"] = dev_usage[d["id"]]

    # Manager acceptance: busy from ACCEPTANCE_STARTED to ACCEPTANCE_ENDED, including
    # the test and contract checks that run before its model call.
    acc_start = acc_end = None
    for e in events:  # newest first
        if e["event_type"] == "ACCEPTANCE_STARTED" and acc_start is None:
            acc_start = e
        elif e["event_type"] == "ACCEPTANCE_ENDED" and acc_end is None:
            acc_end = e
    accepting = bool(acc_start and (acc_end is None
                                    or acc_end["created_at"] < acc_start["created_at"])
                     and acc_start["age_s"] <= ACCEPTANCE_STALE_S)
    if accepting:
        mgr = roles["manager"]
        if not mgr["thinking"]:
            mgr.update(thinking=True, task_id=None, since=_iso(acc_start["created_at"]),
                       elapsed_s=max(0, int(acc_start["age_s"])))
        mgr["activity"] = "整体验收"

    # Edges: the latest handoff event on each.
    last: dict[tuple[str, str], tuple[str, float]] = {}
    for e in events:  # newest first
        key = None
        if e["event_type"] == "TASK_TRANSITION":
            try:
                key = TRANSITION_EDGE.get(json.loads(e["payload_json"] or "{}").get("to"))
            except ValueError:
                key = None
        else:
            key = EVENT_EDGE.get(e["event_type"])
        if key and key not in last:
            last[key] = (e["created_at"], e["age_s"])
    # Manager -> Architect: the Manager finished its plan and handed it to the Architect.
    windows = _acceptance_windows(events)
    for c in recent:  # newest first
        if (role_of(c["role"], c["kind"], role_map) == "manager" and c["task_id"] is None
                and c["status"] == "OK" and c["finished_at"]
                and not _in_windows(c["created_at"], windows)):  # acceptance is not 规划
            last[("manager", "architect")] = (c["finished_at"], c["finished_age_s"])
            break

    live = {
        ("manager", "architect"): roles["architect"]["thinking"]
        and not roles["architect"]["task_id"],
        ("developer", "reviewer"): roles["reviewer"]["thinking"],
    }
    for edge in out["edges"]:
        key = (edge["from"], edge["to"])
        at, age = last.get(key, (None, None))
        edge["last_at"] = _iso(at)
        edge["age_s"] = None if age is None else max(0, int(age))
        edge["active"] = bool(live.get(key)) or (age is not None and age <= window_s)
    return out


AGE = "(julianday('now') - julianday({col})) * 86400"


def _read(conn: sqlite3.Connection, project_id: str | None):
    pc, pp = ("AND c.project_id=?", (project_id,)) if project_id else ("", ())
    running = [dict(r) for r in conn.execute(
        f"""SELECT c.id AS call_id, c.role, c.kind, c.model, c.task_id, t.title AS task_title,
            c.created_at, {AGE.format(col='c.created_at')} AS age_s
            FROM model_calls c LEFT JOIN tasks t ON t.id = c.task_id
            WHERE c.status='RUNNING' {pc} ORDER BY c.id""", pp)]
    recent = [dict(r) for r in conn.execute(
        f"""SELECT c.id AS call_id, c.role, c.kind, c.model, c.task_id, c.status, c.created_at,
            c.finished_at, c.duration_ms, c.run_id, t.title AS task_title,
            CASE WHEN c.status IN ('FAILED','ERROR')
                 THEN substr(c.output_text, 1, 1000) ELSE '' END AS error_text,
            {AGE.format(col='c.finished_at')} AS finished_age_s
            FROM model_calls c LEFT JOIN tasks t ON t.id = c.task_id
            WHERE c.status<>'RUNNING' {pc}
            ORDER BY c.id DESC LIMIT 200""", pp)]
    usage_rows = [dict(r) for r in conn.execute(
        f"""SELECT c.role, c.kind, c.model, c.run_id,
            SUM(c.input_tokens) AS in_t, SUM(c.output_tokens) AS out_t,
            SUM(CASE WHEN COALESCE(c.input_tokens, 0) = 0
                      AND COALESCE(c.output_tokens, 0) = 0
                     THEN 1 ELSE 0 END) AS unmetered
            FROM model_calls c
            WHERE c.status<>'RUNNING' {pc}
            GROUP BY c.role, c.kind, c.model, c.run_id""", pp)]
    if project_id:
        ev_where, ev_params = "WHERE e.project_id=? OR t.project_id=?", (project_id, project_id)
    else:
        ev_where, ev_params = "", ()
    events = [dict(r) for r in conn.execute(
        f"""SELECT e.event_type, e.payload_json, e.created_at,
            {AGE.format(col='e.created_at')} AS age_s
            FROM events e LEFT JOIN tasks t ON t.id = e.task_id {ev_where}
            ORDER BY e.id DESC LIMIT 400""", ev_params)]
    # Retries burned so far by each RUNNING call: model_usage rows with
    # status RETRY written after the call started (same model; same task
    # when the call has one — a planning call has task_id NULL, and so do
    # its retries). Two concurrent calls on one model share the count;
    # the number is a live hint, not an audit figure.
    retry_counts: dict[int, int] = {}
    for c in running:
        q = ("SELECT COUNT(*) FROM model_usage "
             "WHERE status='RETRY' AND model_id=? AND created_at >= ?")
        params: list = [c["model"], c["created_at"]]
        if c["task_id"]:
            q += " AND task_id=?"
            params.append(c["task_id"])
        else:
            q += " AND task_id IS NULL"
        retry_counts[c["call_id"]] = conn.execute(q, params).fetchone()[0]
    return running, recent, events, usage_rows, retry_counts
