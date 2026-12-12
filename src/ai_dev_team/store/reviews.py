"""Reviews, merge records, artifacts, verification and rework bookkeeping."""
from __future__ import annotations

import hashlib
import json
import re
import time
import uuid

from ..domain import Claim, ReviewResult, TaskSpec, TaskStatus

S = TaskStatus

_NODE_RE = re.compile(r"[\w./-]+\.py::[\w\[\]-]+")


def failure_signature(fixes: list[str]) -> str:
    """Stable fingerprint of a rework round's failures.

    The same underlying failure (same failing tests, same preflight problem)
    hashes the same across attempts, while attempt numbers, durations and
    long output tails do not change it. Used to stop re-dispatching a task
    that is stuck on an underspecified contract instead of on execution.
    """
    tokens: set[str] = set()
    for f in fixes:
        for node in _NODE_RE.findall(f or ""):
            tokens.add(node)
        head = (f or "").split("\n", 1)[0].strip()
        head = re.sub(r"\[attempt \d+\]", "", head)
        head = re.sub(r"\d+(\.\d+)?\s*s\b", "", head)
        head = re.sub(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?", "", head)
        if head:
            tokens.add(head)
    return hashlib.sha1("\n".join(sorted(tokens)).encode()).hexdigest()[:12]


class ReviewStore:
    """Mixed into TaskRepository; uses self.db, self.run_id and self._transition."""
    def start_review(self, task_id: str) -> None:
        self.transition(task_id, S.REVIEWING, expected=S.TESTING, reason="tests passed")

    def apply_review(self, result: ReviewResult, execution_id: str | None = None) -> TaskStatus:
        """Record a review and move the task. REWORK keeps history and carries the
        reviewer's required fixes into the next attempt; >max_retries -> BLOCKED (rule 8)."""
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO reviews(id,task_id,execution_id,verdict,score,reviewer_model,
                   findings_json,required_fixes_json) VALUES(?,?,?,?,?,?,?,?)""",
                (str(uuid.uuid4()), result.task_id, execution_id, result.verdict, result.score,
                 result.reviewer_model,
                 json.dumps([f.model_dump() for f in result.findings], ensure_ascii=False),
                 json.dumps(result.required_fixes, ensure_ascii=False)),
            )
            tid = result.task_id
            if result.verdict == "PASS":
                self._transition(conn, tid, S.MERGE_QUEUED, expected=S.REVIEWING,
                                 reason=f"review PASS ({result.score})")
                return S.MERGE_QUEUED
            if result.verdict == "BLOCKED":
                self._transition(conn, tid, S.BLOCKED, expected=S.REVIEWING,
                                 reason="reviewer BLOCKED")
                self._event(conn, "MANAGER_REPLAN", task_id=tid, cause="reviewer blocked")
                return S.BLOCKED
            self._transition(conn, tid, S.REWORK, expected=S.REVIEWING, reason="review REWORK")
            return self._requeue_rework(conn, tid, result.required_fixes, source="审核打回")

    @staticmethod
    def _record_program_review(conn, claim: Claim, source: str, reason: str) -> None:
        """A review-table row for a task that completed without an LLM review.

        Obsolete and verification-only tasks finish on deterministic evidence
        (an AST symbol check, a contract run, test commands) instead of a
        reviewer verdict, so `latest_review` finds nothing for them and
        acceptance reports "(no reviewer verdicts stored yet)". The row is
        honest about its origin: reviewer_model names the program check, not
        a model, and the finding carries the reason. It never moves the task
        (the caller already completed it), and a later LLM verdict supersedes
        it — latest_review orders by recency.
        """
        conn.execute(
            """INSERT INTO reviews(id,task_id,execution_id,verdict,score,reviewer_model,
               findings_json,required_fixes_json) VALUES(?,?,?,?,?,?,?,?)""",
            (str(uuid.uuid4()), claim.task.id, claim.execution_id, "PASS", 100, source,
             json.dumps([{"severity": "info", "description": reason}],
                        ensure_ascii=False),
             "[]"),
        )

    def complete_obsolete(self, claim: Claim, reason: str,
                          *, merge_queued: bool = False) -> TaskStatus:
        """Finish a claimed task whose work is already on the integration branch.

        BLOCKED would be wrong here: dependents wait for COMPLETED and would never run,
        and 重试 would just find the same functions again. Nothing is merged; the final
        整体验收 still checks the whole contract.

        With ``merge_queued`` (v10.38) the attempt branch holds files not on the
        integration branch — the task goes MERGE_QUEUED so the merge queue lands
        them, instead of completing with "nothing merged" and stranding the work
        on a dead branch (T092). The program review row is recorded either way,
        so the integration gate can find it.
        """
        with self.db.transaction() as conn:
            self._check_owner(conn, claim)
            conn.execute(
                """UPDATE executions SET status='SUCCEEDED', finished_at=datetime('now'),
                   exit_code=0 WHERE id=?""", (claim.execution_id,))
            conn.execute("UPDATE agents SET status='IDLE' WHERE id=?", (claim.worker_id,))
            if claim.task.contract_refs:
                # Completing a contract task requires a CONTRACT_REPORT, but the obsolete
                # check only proved that the required symbols exist: it never ran path,
                # command or unchanged-function checks. Record exactly that — a partial
                # report — instead of a full pass the pipeline never earned. The guard
                # in _assert_contract_passed accepts it by name (source + partial), so
                # the exemption is visible here and in the UI.
                conn.execute(
                    """INSERT INTO artifacts(id,task_id,artifact_type,metadata_json)
                       VALUES(?,?,?,?)""",
                    (str(uuid.uuid4()), claim.task.id, "CONTRACT_REPORT",
                     json.dumps({
                         # Not a pass: the contract was never verified end to end.
                         "passed": False,
                         "source": "obsolete",
                         "partial": True,
                         "skipped": ["path", "command", "unchanged-functions"],
                         "reason": reason,
                         "checks": [
                             {"name": f"symbol:{name}", "kind": "symbol",
                              "passed": True, "detail": reason}
                             for name in claim.task.required_symbols
                         ],
                     }, ensure_ascii=False)),
                )
            # No LLM review ever runs for an obsolete task, so record the
            # deterministic symbol check as the review row: without it
            # acceptance finds no reviewer verdict for this task at all.
            self._record_program_review(conn, claim, "obsolete-check", reason)
            target = S.MERGE_QUEUED if merge_queued else S.COMPLETED
            note = ("; files not on integration — queued for merge"
                    if merge_queued else "")
            # v10.41: assigned_worker is kept — the board shows who ran the
            # task (dashboard whoName reads it), and the lease fields below
            # are what actually release the claim. Requeue paths
            # (retry_blocked, retry_task, reopen) still clear it, since a
            # new claim will set it again.
            self._transition(
                conn, claim.task.id, target, expected=S.RUNNING,
                reason=f"already done: {reason}{note}",
                extra_sql=", lease_owner=NULL, lease_expires_at=NULL, lease_pid=NULL, "
                          "commit_sha=NULL, last_error=NULL",
            )
            self._event(conn, "TASK_ALREADY_DONE", task_id=claim.task.id, cause=reason)
            return target

    def complete_verification(self, claim: Claim, *, contract_report: dict | None = None,
                              test_report: dict | None = None,
                              merge_queued: bool = False) -> TaskStatus:
        """Finish a verification-only task without a Developer or a merge.

        There is no code change to review or merge. The deterministic contract check
        and the project's test commands are the evidence; both are stored as artifacts.

        With ``merge_queued`` (v10.38) the attempt branch holds files not on the
        integration branch (e.g. the validation test file the task wrote) — the
        task goes MERGE_QUEUED so the merge queue lands them (T092).
        """
        with self.db.transaction() as conn:
            self._check_owner(conn, claim)
            conn.execute(
                """UPDATE executions SET status='SUCCEEDED', exit_code=0,
                   finished_at=datetime('now') WHERE id=?""", (claim.execution_id,))
            conn.execute("UPDATE agents SET status='IDLE' WHERE id=?", (claim.worker_id,))

            def artifact(kind: str, metadata: dict) -> None:
                conn.execute(
                    """INSERT INTO artifacts(id,task_id,artifact_type,metadata_json)
                       VALUES(?,?,?,?)""",
                    (str(uuid.uuid4()), claim.task.id, kind,
                     json.dumps(metadata, ensure_ascii=False)))

            if contract_report is not None:
                artifact("CONTRACT_REPORT", contract_report)
            if test_report is not None:
                artifact("TEST_REPORT", test_report)
            # Same as complete_obsolete: the deterministic contract run and
            # test commands are the review here, so record them as the row
            # acceptance looks for.
            parts = []
            if contract_report is not None:
                parts.append("contract checks passed")
            if test_report is not None:
                parts.append("test commands passed")
            self._record_program_review(
                conn, claim, "verification-check",
                "verification passed: " + "; ".join(parts) if parts
                else "verification passed")
            target = S.MERGE_QUEUED if merge_queued else S.COMPLETED
            note = ("; files not on integration — queued for merge"
                    if merge_queued else "")
            # v10.41: assigned_worker is kept — the board shows who ran the
            # task (dashboard whoName reads it), and the lease fields below
            # are what actually release the claim. Requeue paths
            # (retry_blocked, retry_task, reopen) still clear it, since a
            # new claim will set it again.
            self._transition(
                conn, claim.task.id, target, expected=S.RUNNING,
                reason="verification passed" + note,
                extra_sql=", lease_owner=NULL, lease_expires_at=NULL, lease_pid=NULL, "
                          "commit_sha=NULL, last_error=NULL",
            )
            self._event(conn, "VERIFICATION_PASSED", task_id=claim.task.id)
            return target

    def complete_fast_lane(self, claim: Claim, *, contract_report: dict | None = None,
                           test_report: dict | None = None) -> TaskStatus:
        """Fast-lane finish: one model did the work, deterministic program checks passed.

        Called after ``finish_execution`` closed the execution as SUCCEEDED, so
        unlike complete_verification it must NOT check the lease (already
        released) — the task is TESTING here. The program checks are the
        evidence, so they are stored exactly like a verification completion's:
        the contract/test reports as artifacts and a program review row whose
        reviewer_model is "fast-lane-check". The row is an honest program
        verdict — it never pretends a Reviewer model passed the task. The task
        enters MERGE_QUEUED; the caller drains the merge queue so the files
        land on the integration branch.
        """
        with self.db.transaction() as conn:
            def artifact(kind: str, metadata: dict) -> None:
                conn.execute(
                    """INSERT INTO artifacts(id,task_id,artifact_type,metadata_json)
                       VALUES(?,?,?,?)""",
                    (str(uuid.uuid4()), claim.task.id, kind,
                     json.dumps(metadata, ensure_ascii=False)))

            if contract_report is not None:
                artifact("CONTRACT_REPORT", contract_report)
            if test_report is not None:
                artifact("TEST_REPORT", test_report)
            parts = []
            if contract_report is not None:
                parts.append("contract checks passed")
            if test_report is not None:
                parts.append("test commands passed")
            self._record_program_review(
                conn, claim, "fast-lane-check",
                "fast lane: one model implemented a trivial task; "
                + ("; ".join(parts) if parts else "program checks passed"))
            # The state machine only allows TESTING -> REVIEWING -> MERGE_QUEUED
            # (never TESTING straight to MERGE_QUEUED); both steps happen in
            # this one transaction, so no intermediate state is ever visible.
            # The program review row above is the review stage's verdict, and
            # it is what the MERGE_QUEUED assertion (rule 5) checks.
            self._transition(conn, claim.task.id, S.REVIEWING, expected=S.TESTING,
                             reason="fast-lane program review recorded")
            self._transition(conn, claim.task.id, S.MERGE_QUEUED, expected=S.REVIEWING,
                             reason="fast-lane program checks passed")
            self._event(conn, "FAST_LANE_PASSED", task_id=claim.task.id,
                        cause="fast-lane program checks passed")
        return S.MERGE_QUEUED

    def fail_verification(self, claim: Claim, reason: str, *,
                          contract_report: dict | None = None,
                          test_report: dict | None = None) -> TaskStatus:
        """A verification task found a real failure; the Manager must decide what to do."""
        reason = reason[:2000]
        with self.db.transaction() as conn:
            self._check_owner(conn, claim)
            conn.execute(
                """UPDATE executions SET status='FAILED', exit_code=1,
                   finished_at=datetime('now') WHERE id=?""", (claim.execution_id,))
            conn.execute("UPDATE agents SET status='IDLE' WHERE id=?", (claim.worker_id,))
            for kind, report in (("CONTRACT_REPORT", contract_report),
                                 ("TEST_REPORT", test_report)):
                if report is None:
                    continue
                conn.execute(
                    """INSERT INTO artifacts(id,task_id,artifact_type,metadata_json)
                       VALUES(?,?,?,?)""",
                    (str(uuid.uuid4()), claim.task.id, kind,
                     json.dumps(report, ensure_ascii=False)))
            self._transition(
                conn, claim.task.id, S.BLOCKED, expected=S.RUNNING,
                reason=f"verification failed: {reason}",
                extra_sql=", lease_owner=NULL, lease_expires_at=NULL, lease_pid=NULL, "
                          "assigned_worker=NULL, last_error=?",
                extra_params=(reason,),
            )
            self._event(conn, "MANAGER_REPLAN", task_id=claim.task.id,
                        cause="verification failed")
            return S.BLOCKED

    def fail_dependency(self, task_id: str, failures: list[str], *,
                        failure_type: str = "dependency_error",
                        source: str = "基线/依赖错误") -> TaskStatus:
        """A missing dependency/baseline must not consume a Developer rework.

        TESTING -> FAILED -> BLOCKED, with the classified type in ``last_error`` and a
        MANAGER_REPLAN event. The Manager (or a new plan) fixes the baseline; the
        Developer is not asked to edit business code for a missing module.
        """
        message = "; ".join(failures)[:2000] or failure_type
        with self.db.transaction() as conn:
            self._transition(conn, task_id, S.FAILED, expected=S.TESTING,
                             reason=f"{source}: {failure_type}",
                             extra_sql=", last_error=?", extra_params=(message,))
            self._transition(conn, task_id, S.BLOCKED,
                             reason=f"{source} requires a baseline fix")
            self._event(conn, "MANAGER_REPLAN", task_id=task_id,
                        cause=failure_type, failures=failures[:20])
        return S.BLOCKED

    def fail_tests(self, task_id: str, failures: list[str], *, source: str = "测试未通过",
                   reason: str = "tests failed") -> TaskStatus:
        """Test gate failed: TESTING -> REWORK -> READY (with failures as fixes) or BLOCKED.

        ``source`` labels the rework note on the board; the empty-diff and conflict
        gates reuse this path but are not test failures.
        """
        with self.db.transaction() as conn:
            self._transition(conn, task_id, S.REWORK, expected=S.TESTING, reason=reason)
            return self._requeue_rework(conn, task_id, failures, source=source)

    def fail_review(self, task_id: str, failures: list[str], *,
                    source: str = "Reviewer · 契约检查",
                    reason: str = "reviewer preflight failed") -> TaskStatus:
        """Reviewer preflight failed: REVIEWING -> REWORK -> READY or BLOCKED.

        The Reviewer owns this gate, but it is deterministic: the model is never
        called when the preflight fails.
        """
        with self.db.transaction() as conn:
            self._transition(conn, task_id, S.REWORK, expected=S.REVIEWING, reason=reason)
            return self._requeue_rework(conn, task_id, failures, source=source)

    def fail_review_error(self, task_id: str, error: str) -> TaskStatus:
        """Reviewer call failed and the pipeline gave up retrying: REVIEWING -> BLOCKED.

        A failed review is not a code problem, so it must not go back to the Developer
        as REWORK, and it must not sit silently in REVIEWING: nothing re-triggers a
        REVIEWING task (the scheduler only fires on TESTING entry; resume_stuck only
        runs on restart), and the board never surfaces the REVIEW_ERROR artifact, so
        a parked task waits forever with no feedback. Escalate like the rework-budget
        path: BLOCKED with a decision question in ``last_error`` so the issues page
        surfaces it under 需裁决, and a MANAGER_REPLAN event carrying the cause.
        Fix the Reviewer config, then retry blocked tasks.
        """
        first = (error.strip().splitlines() or [""])[0][:500]
        with self.db.transaction() as conn:
            self._transition(
                conn, task_id, S.BLOCKED, expected=S.REVIEWING,
                reason="reviewer call failed",
                extra_sql=", last_error=?",
                extra_params=((f"需裁决：审核失败：{first}。请先修好 Reviewer 配置"
                              "（模型/Key/额度），再重试阻塞任务。"),),
            )
            self._event(conn, "MANAGER_REPLAN", task_id=task_id,
                        cause="reviewer call failed", error=error[:2000])
        return S.BLOCKED

    def merge_failed(self, task_id: str, fixes: list[str]) -> TaskStatus:
        """Merge conflict or post-merge regression: MERGE_QUEUED -> REWORK -> READY/BLOCKED."""
        with self.db.transaction() as conn:
            self._transition(conn, task_id, S.REWORK, expected=S.MERGE_QUEUED,
                             reason="merge conflict / regression")
            return self._requeue_rework(conn, task_id, fixes, source="合并冲突")

    def _requeue_rework(self, conn, tid: str, fixes: list[str],
                        source: str = "返工") -> TaskStatus:
        row = conn.execute("SELECT retry_count, max_retries, rework_notes_json, "
                           "last_failure_signature FROM tasks WHERE id=?", (tid,)).fetchone()
        sig = failure_signature(fixes)
        first = (fixes[0].splitlines()[0] if fixes else "").strip()
        if row["last_failure_signature"] and row["last_failure_signature"] == sig:
            # Same failure twice in a row: the Developer is stuck on an
            # underspecified contract, not on execution. Stop burning the
            # retry budget; BLOCKED with a decision question the issues page
            # surfaces (last_error), and MANAGER_REPLAN carries the cause.
            self._transition(
                conn, tid, S.BLOCKED, reason="同一失败重复出现，需裁决口径",
                extra_sql=", last_error=?",
                extra_params=((f"需裁决：同一失败连续出现两次（{source}），不要再派给 Developer 重试。"
                              f"{first} 需 Manager 或人工裁定以哪边为准（改测试还是改实现、扩 owned files 还是改验收标准）。"),),
            )
            self._event(conn, "MANAGER_REPLAN", task_id=tid, cause="同一失败重复出现，需裁决口径")
            return S.BLOCKED
        if row["retry_count"] >= row["max_retries"]:
            self._transition(
                conn, tid, S.BLOCKED, reason="rework limit reached",
                extra_sql=", last_error=?",
                extra_params=((f"需裁决：返工次数已用完（{source}）。{first} "
                              "需 Manager 或人工重新规划或手动处理，不要再自动重试。"),),
            )
            self._event(conn, "MANAGER_REPLAN", task_id=tid, cause="rework limit reached")
            return S.BLOCKED
        # Number the note by the attempt that actually ran, not retry_count (which any
        # user retry/reopen resets): otherwise a rework of the 4th attempt is labelled
        # "[attempt 1]" and the Developer reads a false history.
        latest = conn.execute(
            "SELECT attempt_no FROM task_attempts WHERE task_id=? "
            "ORDER BY attempt_no DESC LIMIT 1", (tid,)).fetchone()
        attempt = latest["attempt_no"] if latest else row["retry_count"] + 1
        notes = json.loads(row["rework_notes_json"] or "[]") + [
            f"[attempt {attempt}][{source}] {f}" for f in fixes]
        self._transition(
            conn, tid, S.READY, reason=f"rework {attempt}",
            extra_sql=", retry_count=retry_count+1, rework_notes_json=?, last_failure_signature=?",
            extra_params=(json.dumps(notes, ensure_ascii=False), sig),
        )
        return S.READY

    def latest_execution(self, task_id: str) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM executions WHERE task_id=? ORDER BY started_at DESC, rowid DESC "
                "LIMIT 1", (task_id,)).fetchone()
            return dict(row) if row else None

    def task_spec(self, task_id: str) -> TaskSpec:
        t = self.get_task(task_id)
        with self.db.connect() as conn:
            deps = [r[0] for r in conn.execute(
                "SELECT depends_on_task_id FROM task_dependencies WHERE task_id=?", (task_id,))]
            owned = json.loads(t["owned_files_json"] or "[]")
            # Read-only context for the Developer: the implementation files
            # this task's dependencies own (what a test task must match).
            refs: list[str] = []
            for dep in deps:
                row = conn.execute(
                    "SELECT owned_files_json FROM tasks WHERE id=?", (dep,)).fetchone()
                if row is None:
                    continue
                for f in json.loads(row["owned_files_json"] or "[]"):
                    if f not in owned and f not in refs:
                        refs.append(f)
        return TaskSpec(
            id=t["id"], project_id=t["project_id"], title=t["title"],
            description=t["description"],
            acceptance_criteria=json.loads(t["acceptance_criteria_json"]),
            required_capabilities=json.loads(t["required_capabilities_json"]),
            owned_files=owned,
            required_symbols=json.loads(t["required_symbols_json"] or "[]"),
            contract_refs=json.loads(t["contract_refs_json"] or "[]"),
            reference_files=refs,
            dependencies=deps, priority=t["priority"], max_retries=t["max_retries"],
            fast_lane=bool(t.get("fast_lane") or 0))

    def rework_notes(self, task_id: str) -> list[str]:
        return json.loads(self.get_task(task_id)["rework_notes_json"] or "[]")

    def add_artifact(self, task_id: str, artifact_type: str, metadata: dict,
                     path: str | None = None, commit_sha: str | None = None) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO artifacts(id,task_id,artifact_type,path,commit_sha,metadata_json)
                   VALUES(?,?,?,?,?,?)""",
                (str(uuid.uuid4()), task_id, artifact_type, path, commit_sha,
                 json.dumps(metadata, ensure_ascii=False)))

    # ----- steering notes: user instructions queued for the next execution -----
    def add_steering_note(self, task_id: str, text: str) -> None:
        self.add_artifact(task_id, "STEERING_NOTE",
                          {"text": text, "consumed_at": None})

    def steering_notes(self, task_id: str, *, pending_only: bool = False) -> list[dict]:
        with self.db.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                """SELECT * FROM artifacts WHERE task_id=? AND artifact_type='STEERING_NOTE'
                   ORDER BY created_at, rowid""", (task_id,))]
        out = []
        for r in rows:
            try:
                meta = json.loads(r["metadata_json"] or "{}")
            except (TypeError, ValueError):
                meta = {}
            if pending_only and meta.get("consumed_at"):
                continue
            out.append({"id": r["id"], "text": meta.get("text", ""),
                        "created_at": r["created_at"],
                        "consumed_at": meta.get("consumed_at")})
        return out

    def consume_steering_notes(self, task_id: str) -> list[str]:
        """Mark every pending note consumed; return their texts for the prompt."""
        notes = self.steering_notes(task_id, pending_only=True)
        if not notes:
            return []
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        with self.db.transaction() as conn:
            for n in notes:
                conn.execute(
                    "UPDATE artifacts SET metadata_json=? WHERE id=?",
                    (json.dumps({"text": n["text"], "consumed_at": stamp},
                                ensure_ascii=False), n["id"]))
        return [n["text"] for n in notes]

    def latest_artifact(self, task_id: str, artifact_type: str) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute(
                """SELECT * FROM artifacts WHERE task_id=? AND artifact_type=?
                   ORDER BY created_at DESC, rowid DESC LIMIT 1""",
                (task_id, artifact_type),
            ).fetchone()
            if row is None:
                return None
            item = dict(row)
            item["metadata"] = json.loads(item.pop("metadata_json") or "{}")
            return item

    def test_reports(self, task_ids: list[str]) -> list[dict]:
        """Every stored TEST_REPORT for these tasks, oldest first.

        ``seq`` is the insertion order: acceptance needs it to tell which run is the
        newest, because artifact timestamps only have second resolution.
        """
        ids = [i for i in dict.fromkeys(task_ids or []) if i]
        if not ids:
            return []
        q = ",".join("?" * len(ids))
        with self.db.connect() as conn:
            rows = conn.execute(
                f"""SELECT rowid AS seq, task_id, commit_sha, metadata_json FROM artifacts
                    WHERE artifact_type='TEST_REPORT' AND task_id IN ({q})
                    ORDER BY rowid""", ids).fetchall()
        out = []
        for r in rows:
            try:
                metadata = json.loads(r["metadata_json"] or "{}")
            except (TypeError, ValueError):
                continue
            out.append({"seq": r["seq"], "task_id": r["task_id"],
                        "commit_sha": r["commit_sha"], "metadata": metadata})
        return out

    def passing_regressions(self, commit_shas: list[str]) -> set[str]:
        """Which of these merge commits have a passing REGRESSION_REPORT recorded."""
        ids = [s for s in dict.fromkeys(commit_shas or []) if s]
        if not ids:
            return set()
        q = ",".join("?" * len(ids))
        with self.db.connect() as conn:
            rows = conn.execute(
                f"""SELECT commit_sha, metadata_json FROM artifacts
                    WHERE artifact_type='REGRESSION_REPORT' AND commit_sha IN ({q})""",
                ids).fetchall()
        passed: set[str] = set()
        for r in rows:
            try:
                metadata = json.loads(r["metadata_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if metadata.get("passed") is True:
                passed.add(r["commit_sha"])
        return passed

    def set_worktree(self, task_id: str, path: str, branch: str) -> None:
        with self.db.transaction() as conn:
            conn.execute("UPDATE tasks SET worktree_path=?, branch_name=? WHERE id=?",
                         (path, branch, task_id))
