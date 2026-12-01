# Task state machine

`TaskRepository` is the only writer. The scheduler, test/review pipeline, merge queue and
plan saver call named repository methods; they do not update `tasks.status` directly.

## Transition matrix

| From | To | Trigger | Preconditions | Side effects |
|---|---|---|---|---|
| PENDING | READY | `promote_ready()` | all dependencies COMPLETED | emits `TASK_TRANSITION` |
| PENDING | BLOCKED | scheduler/verification | dependency cannot be satisfied | task stays out of the queue |
| PENDING | CANCELLED | `save_plan()` supersede | a newer plan was saved | run worktree cleaned by CLI |
| READY | ASSIGNED | `claim_next()` | no ACTIVE execution for worker | lease + ACTIVE execution + `agents.status=BUSY` |
| READY | BLOCKED | `retry_blocked()` / verification | retry budget exhausted or manual block | `MANAGER_REPLAN` event |
| READY | CANCELLED | `save_plan()` | superseded by newer plan | RUNNING calls become STALE |
| ASSIGNED | RUNNING | `mark_running(claim)` | caller still owns the lease | execution becomes the live task |
| ASSIGNED | READY | `recover_expired_leases()` | lease expired or worker pid is gone | execution ABANDONED, lease cleared |
| ASSIGNED | FAILED | execution failure | worker returned a failure | rework/failure counters updated |
| ASSIGNED | BLOCKED | execution failure | retry budget exhausted | `MANAGER_REPLAN` event |
| RUNNING | TESTING | `finish_execution(success=True)` | worker succeeded | commit SHA recorded |
| RUNNING | READY | `finish_execution(success=False)` | retry budget remains | execution recorded as failed |
| RUNNING | REWORK | pipeline failure | review/test asks for fixes | rework notes appended |
| RUNNING | FAILED | `finish_execution` | retry budget remains | execution recorded as failed |
| RUNNING | BLOCKED | `finish_execution` | retry budget exhausted | `MANAGER_REPLAN` event |
| RUNNING | COMPLETED | `complete_obsolete()` | required symbols already exist | synthetic CONTRACT_REPORT |
| TESTING | REVIEWING | `start_review()` | test gate passed | execution is no longer active |
| TESTING | REWORK | `fail_tests()` | tests failed and retries remain | rework notes appended |
| TESTING | FAILED | `fail_tests()` | tests failed, no retry path | task leaves the queue |
| TESTING | CANCELLED | `save_plan()` | superseded by newer plan | worktree cleanup |
| REVIEWING | MERGE_QUEUED | `apply_review(PASS)` | latest review is PASS | execution commit recorded |
| REVIEWING | REWORK | `apply_review(REWORK)` | review found fixes | rework notes, retry counter |
| REVIEWING | BLOCKED | `apply_review(BLOCKED)` / retries exhausted | no retry path | `MANAGER_REPLAN` event |
| REVIEWING | CANCELLED | `save_plan()` | superseded by newer plan | worktree cleanup |
| REWORK | READY | review/rework flow | fixes were recorded | task may be claimed again |
| REWORK | BLOCKED | retry budget exhausted | no further attempts | `MANAGER_REPLAN` event |
| MERGE_QUEUED | MERGED | `record_merge()` | review PASS, contract gate passed | merge artifact + commit SHA |
| MERGE_QUEUED | REWORK | `merge_failed()` | merge/test conflict | rework notes |
| MERGE_QUEUED | BLOCKED | `merge_failed()` | no retry path | task leaves the queue |
| MERGE_QUEUED | CANCELLED | `save_plan()` | superseded by newer plan | worktree cleanup |
| MERGED | COMPLETED | integration verification | merged commit is in integration | completion event |
| BLOCKED | READY | `retry_blocked()` | user fixed the cause | retry counter reset, lease cleared |
| BLOCKED | PENDING | `retry_blocked()` | dependencies still open | task waits for dependencies |
| FAILED | READY | retry path | retry budget remains | retry counter updated |
| COMPLETED | — | terminal | — | history remains |
| CANCELLED | — | terminal | — | history remains |

## Guards

- `READY` requires every dependency to be `COMPLETED`.
- `MERGE_QUEUED` requires a PASS review and a passed contract report.
- `COMPLETED` also requires a passed contract report when the task has contract refs.
- All writes use conditional `UPDATE ... WHERE status = <expected>` inside `BEGIN IMMEDIATE`;
  a concurrent winner gets `TransitionError`.

## Plan supersede

`save_plan()` accepts an optional `worktrees` handle from the CLI. It holds the repository
lock while it:

1. cancels stale tasks (including TESTING/REVIEWING/MERGE_QUEUED),
2. marks their RUNNING model calls STALE,
3. deletes their worktrees immediately; any remaining unmerged `aidt/` branches of `CANCELLED` tasks are cleaned up once the merge queue drains.

It refuses to run while an ACTIVE execution or a fresh RUNNING model call exists.
