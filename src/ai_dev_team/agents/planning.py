"""Manager (plan) and Architect (task DAG), orchestrated with LangGraph.

Flow: manager -> architect -> validate -> (invalid and attempts left) architect | done
All LLM output is Pydantic-validated; DAGs with cycles, unknown deps, missing
acceptance criteria or unsafe paths are rejected before anything touches SQLite.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Literal, TypedDict

from pydantic import BaseModel, Field, field_validator

from ..contract import RequirementContract, extract_contract, validate_contract
from ..contract_verifier import audit_plan, function_names, is_verification_task
from ..domain import TaskSpec
from ..llm import LLMClient
from ..repository import find_cycle
from .prompts import ARCHITECT_SYSTEM, MANAGER_SYSTEM

UNSAFE_PATH = re.compile(r"(^|[\s'\"`])(/|~|\.\./)|\.env\b|\.ssh\b|id_rsa|Keychain", re.IGNORECASE)

# A criterion that asks the Reviewer to verify something. Such a criterion is
# redundant: no task reaches acceptance without a reviewer verdict, so the
# review stage itself IS the reviewer verification. A checkable claim must be
# a command check; a genuinely subjective one must name the quality itself
# ("dark mode looks right"), never the reviewer. Shared by the planner
# validation (validate_graph) and the acceptance guardrail, so the two can
# never drift apart on what counts as reviewer-verification phrasing.
_REVIEWER_VERIFIES_RE = re.compile(
    r"(?i)^\s*(?:the\s+)?reviewer\s+(?:verif\w*|confirm\w*|check\w*|sign(?:s|ed)?[-\s]?off)\b")


def is_reviewer_verification_criterion(text: str) -> bool:
    """True when a criterion asks the Reviewer to verify something."""
    return bool(_REVIEWER_VERIFIES_RE.match(text or ""))


class Milestone(BaseModel):
    name: str
    goal: str


class AcceptanceCheck(BaseModel):
    """How one completion criterion is verified at the end of the project.

    kind "command": a program checks it; exit code 0 means met (the Manager cannot
    overrule it). kind "manual": only a person can judge it (looks, feel, wording);
    it goes to the human acceptance checklist."""
    criterion: str
    kind: Literal["command", "manual"] = "manual"
    command: list[str] = Field(default_factory=list,
                               description="argv run in the repo root, no shell; for kind=command")
    how_to_verify: str = Field(default="", description="steps a person follows; for kind=manual")


class ProjectPlan(BaseModel):
    summary: str
    assumptions: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    milestones: list[Milestone] = Field(min_length=1)
    completion_criteria: list[str] = Field(min_length=1)
    acceptance_checks: list[AcceptanceCheck] = Field(
        default_factory=list, description="one entry per completion criterion")

    def checks(self) -> list[AcceptanceCheck]:
        """Every completion criterion with its check; criteria without one are manual.

        One check per criterion: a command check wins over a manual twin.
        The planner used to write the same criterion twice (a pytest command
        plus a "reviewer confirms" manual), so the acceptance page showed
        both "通过・程序判定" and "需你判断" for the same words.
        """
        by: dict[str, AcceptanceCheck] = {}
        order: list[str] = []
        for c in self.acceptance_checks:
            prev = by.get(c.criterion)
            if prev is None:
                by[c.criterion] = c
                order.append(c.criterion)
            elif prev.kind == "manual" and c.kind == "command":
                by[c.criterion] = c  # the program check is the whole verification
        out = [by[k] for k in order]
        for crit in self.completion_criteria:
            if crit not in by:
                out.append(AcceptanceCheck(criterion=crit, kind="manual"))
        return out


class PlannedTask(BaseModel):
    key: str = Field(description="short unique key, e.g. T001")
    title: str
    description: str
    acceptance_criteria: list[str] = Field(min_length=1)
    dependencies: list[str] = Field(default_factory=list, description="keys of other tasks")
    files: list[str] = Field(default_factory=list, description="repo-relative paths it owns")
    priority: int = Field(default=5, ge=1, le=10)
    complexity: str = Field(default="simple", description="simple | complex")
    # v10.39: opt-in single-model fast lane. Only for a trivial task —
    # complexity simple, exactly one owned file, no dependencies, not a
    # verification task (see validate_graph). The flag only skips the Reviewer
    # model call; the program checks still run and still gate the merge.
    fast_lane: bool = False

    @field_validator("key")
    @classmethod
    def key_ok(cls, v: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", v):
            raise ValueError("key must be 1-32 chars of [A-Za-z0-9_-]")
        return v


class TaskGraph(BaseModel):
    tasks: list[PlannedTask] = Field(min_length=1)


def validate_graph(graph: TaskGraph, max_tasks: int = 30) -> list[str]:
    problems: list[str] = []
    keys = [t.key for t in graph.tasks]
    if len(set(keys)) != len(keys):
        problems.append("duplicate task keys")
    if len(keys) > max_tasks:
        problems.append(f"too many tasks ({len(keys)} > {max_tasks}); merge small tasks")
    known = set(keys)
    for t in graph.tasks:
        if not t.acceptance_criteria or any(not c.strip() for c in t.acceptance_criteria):
            problems.append(f"{t.key}: empty acceptance criteria")
        for c in t.acceptance_criteria:
            if is_reviewer_verification_criterion(c):
                problems.append(
                    f"{t.key}: acceptance criterion asks the Reviewer to verify it "
                    f"({c[:80]!r}); write the command check that proves it, or name "
                    "the quality itself — the review stage already is the reviewer "
                    "verification")
        for d in t.dependencies:
            if d not in known:
                problems.append(f"{t.key}: unknown dependency {d}")
        for f in t.files:
            if UNSAFE_PATH.search(f):
                problems.append(f"{t.key}: unsafe path {f!r}")
        if t.fast_lane:
            # v10.39: the fast lane is narrow by design — a task that does not
            # meet the criteria must not be flagged for it. The scheduler
            # re-checks eligibility at runtime (handoff.fast_lane_eligible).
            if t.complexity != "simple":
                problems.append(
                    f"{t.key}: fast_lane requires complexity 'simple', "
                    f"got {t.complexity!r}")
            if len(t.files) != 1:
                problems.append(
                    f"{t.key}: fast_lane requires exactly one owned file, "
                    f"got {len(t.files)}")
            if t.dependencies:
                problems.append(
                    f"{t.key}: fast_lane requires no dependencies, "
                    f"got {t.dependencies}")
            probe = TaskSpec(id=t.key, project_id="", title=t.title,
                             description=t.description,
                             acceptance_criteria=t.acceptance_criteria)
            if is_verification_task(probe):
                problems.append(
                    f"{t.key}: fast_lane cannot be used for a verification task")
    cycle = find_cycle({t.key: set(t.dependencies) for t in graph.tasks})
    if cycle:
        problems.append("dependency cycle: " + " -> ".join(cycle))
    return problems


def to_task_specs(graph: TaskGraph, project_id: str, max_retries: int = 3,
                  taken: set[str] | frozenset[str] = frozenset(),
                  contract: RequirementContract | None = None) -> list[TaskSpec]:
    """Namespace keys by project so ids stay globally unique in SQLite.

    When the project already has tasks with the same ids (a second plan for the
    same project), the new tasks are renumbered after the highest existing
    number, e.g. T006, T007, ..., and their dependencies follow.
    """
    rename: dict[str, str] = {}
    if any(f"{project_id}:{t.key}" in taken for t in graph.tasks):
        nums = [int(m.group(1)) for i in taken
                if i.startswith(project_id + ":") and (m := re.search(r"(\d+)$", i))]
        n = max(nums, default=0)
        for t in graph.tasks:
            while True:
                n += 1
                key = f"T{n:03d}"
                if f"{project_id}:{key}" not in taken:
                    break
            rename[t.key] = key

    def tid(key: str) -> str:
        return f"{project_id}:{rename.get(key, key)}"

    specs: list[TaskSpec] = []
    for t in graph.tasks:
        refs = [f for f in t.files if contract and f in contract.artifacts] if contract else []
        required = [name for ref in refs for name in contract.symbols.get(ref, [])] if contract else []
        description = t.description
        if t.files:
            description += "\n\nOwned files: " + ", ".join(t.files)
        if required:
            description += "\n\nRequired symbols (keep exact names): " + ", ".join(required)
        specs.append(TaskSpec(
            id=tid(t.key), project_id=project_id, title=t.title,
            description=description,
            acceptance_criteria=t.acceptance_criteria,
            dependencies=[tid(d) for d in t.dependencies],
            required_capabilities=[t.complexity],
            owned_files=list(t.files),
            required_symbols=required,
            contract_refs=refs,
            priority=t.priority, max_retries=max_retries,
            fast_lane=t.fast_lane,
        ))
    return specs


class PlanningState(TypedDict, total=False):
    request: str
    project_context: str
    contract: RequirementContract
    plan: ProjectPlan
    graph: TaskGraph
    problems: list[str]
    attempts: int


_INVENTORY_SKIP = {
    ".git", ".hg", ".svn", ".venv", "venv", "env", "node_modules", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".nox", "dist", "build",
    "coverage", "htmlcov",
}
_INVENTORY_MAX_FILE_BYTES = 200_000


def _python_files(root: Path):
    """Project Python files, skipping VCS, virtualenvs and build/cache trees."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if d not in _INVENTORY_SKIP and not d.startswith("."))
        for name in sorted(filenames):
            if name.endswith(".py"):
                yield Path(dirpath) / name


def repository_inventory(root: Path | None, max_files: int = 60,
                         max_chars: int = 8_000) -> str:
    """Compact read-only overview of the tree new tasks will start from.

    A request rarely names a file. Without this inventory the Manager invents a
    module (calc-demo: src/calc.py) even though the project already has a module
    with the same import name (calc/ops.py), which then creates parallel code and
    import conflicts. Functions are listed so the Architect can add only what is
    missing and choose the existing file.
    """
    if root is None:
        return ""
    base = Path(root).resolve()
    if not base.is_dir():
        return ""
    files = list(_python_files(base))

    def rank(path: Path) -> tuple[int, str]:
        rel = path.relative_to(base)
        if len(rel.parts) == 1:
            return 0, rel.as_posix()
        if rel.parts[0] in {"tests", "test"}:
            return 1, rel.as_posix()
        return 2, rel.as_posix()

    rows: list[str] = []
    chars = 0
    for path in sorted(files, key=rank):
        rel = path.relative_to(base).as_posix()
        try:
            if path.stat().st_size > _INVENTORY_MAX_FILE_BYTES:
                note = "large file; not scanned"
            else:
                names = function_names(path.read_text(encoding="utf-8"))
                note = ", ".join(names) if names else "no top-level functions"
        except (OSError, UnicodeDecodeError, SyntaxError):
            note = "unreadable or invalid Python"
        line = f"- {rel}: {note}"
        if len(rows) >= max_files or chars + len(line) + 1 > max_chars:
            rows.append("- … more Python files omitted")
            break
        rows.append(line)
        chars += len(line) + 1
    if not rows:
        return ""
    return (
        "Existing repository inventory (read-only; this is the tree tasks will start "
        "from). Reuse these modules and tests. Do not create a second module with the "
        "same import name in another directory (for example src/calc.py when calc/ "
        "already exists); extend the existing file unless the request names a new "
        "path:\n" + "\n".join(rows)
    )


def existing_code_context(root: Path | None, contract: RequirementContract) -> str:
    """Tell the planner which files and functions already exist.

    The contract block preserves explicitly named paths and symbols.  The inventory
    covers the much more common case where the request does not name a file: the
    planner must still see the real repository before choosing where code goes.
    """
    if root is None:
        return ""
    base = Path(root).resolve()
    rows: list[str] = []
    for artifact in contract.artifacts:
        if not artifact.endswith(".py"):
            continue
        target = (base / artifact).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            continue
        if not target.is_file():
            continue
        try:
            names = function_names(target.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        if names:
            rows.append(f"- {artifact}: {', '.join(names)}")
        else:
            rows.append(f"- {artifact}: exists with no functions")
    blocks: list[str] = []
    if rows:
        blocks.append(
            "Existing files and functions named by the request. Preserve them exactly; "
            "a task may add missing functions, but must not recreate files or "
            "reimplement/modify these unless the request explicitly allows it:\n"
            + "\n".join(rows))
    inventory = repository_inventory(base)
    if inventory:
        blocks.append(inventory)
    return "\n\n".join(blocks)


def _with_existing_code(context: str, root: Path | None,
                        contract: RequirementContract) -> str:
    inventory = existing_code_context(root, contract)
    if not inventory:
        return context
    return (context + "\n\n" if context else "") + inventory


class Planner:
    def __init__(self, llm: LLMClient, manager_id: str = "manager",
                 architect_id: str = "architect", max_attempts: int = 3,
                 project_root: Path | None = None):
        self.llm = llm
        self.manager_id = manager_id
        self.architect_id = architect_id
        self.max_attempts = max_attempts
        self.project_root = project_root

    # Interfaces from the spec ------------------------------------------------
    def plan_project(self, request: str, project_context: str = "",
                     contract: RequirementContract | None = None) -> ProjectPlan:
        user = f"User request:\n{request}\n\nProject context:\n{project_context or '(none)'}"
        if contract and contract.has_hard_contract():
            user += ("\n\nImmutable requirement contract (do not rename or relocate):\n"
                     + contract.model_dump_json(indent=2))
        return self.llm.complete_json(self.manager_id, MANAGER_SYSTEM, user, ProjectPlan)

    def design_tasks(self, plan: ProjectPlan, problems: list[str] | None = None,
                     contract: RequirementContract | None = None,
                     project_context: str = "") -> TaskGraph:
        user = "Approved plan:\n" + plan.model_dump_json(indent=2)
        if project_context:
            user += "\n\nProject context:\n" + project_context
        if contract and contract.has_hard_contract():
            user += ("\n\nImmutable requirement contract (paths and symbols are exact):\n"
                     + contract.model_dump_json(indent=2))
        if problems:
            user += "\n\nYour previous task graph was rejected:\n- " + "\n- ".join(problems)
        return self.llm.complete_json(self.architect_id, ARCHITECT_SYSTEM, user, TaskGraph)

    # Graph ---------------------------------------------------------------
    def _manager_node(self, s: PlanningState) -> PlanningState:
        return {"plan": self.plan_project(s["request"], s.get("project_context", ""),
                                          s.get("contract")),
                "attempts": 0}

    def _architect_node(self, s: PlanningState) -> PlanningState:
        graph = self.design_tasks(s["plan"], s.get("problems"), s.get("contract"),
                                  s.get("project_context", ""))
        return {"graph": graph, "attempts": s.get("attempts", 0) + 1}

    def _validate_node(self, s: PlanningState) -> PlanningState:
        problems = validate_graph(s["graph"])
        contract = s.get("contract")
        if contract:
            problems.extend(validate_contract(s["graph"].tasks, contract, self.project_root))
            if self.project_root is not None:
                problems.extend(audit_plan(self.project_root, contract, s["graph"].tasks))
        return {"problems": problems}

    def _route(self, s: PlanningState) -> str:
        if s.get("problems") and s.get("attempts", 0) < self.max_attempts:
            return "architect"
        return "done"

    def run(self, request: str, project_context: str = "") -> PlanningState:
        contract = extract_contract(request)
        context = _with_existing_code(project_context, self.project_root, contract)
        state: PlanningState = {"request": request, "project_context": context,
                                "contract": contract}
        try:
            from langgraph.graph import END, StateGraph
        except ImportError:  # sequential fallback with identical semantics
            state |= self._manager_node(state)
            while True:
                state |= self._architect_node(state)
                state |= self._validate_node(state)
                if self._route(state) == "done":
                    return state
        g = StateGraph(PlanningState)
        g.add_node("manager", self._manager_node)
        g.add_node("architect", self._architect_node)
        g.add_node("validate", self._validate_node)
        g.set_entry_point("manager")
        g.add_edge("manager", "architect")
        g.add_edge("architect", "validate")
        g.add_conditional_edges("validate", self._route, {"architect": "architect", "done": END})
        return g.compile().invoke(state)
