"""Manager (plan) and Architect (task DAG), orchestrated with LangGraph.

Flow: manager -> architect -> validate -> (invalid and attempts left) architect | done
All LLM output is Pydantic-validated; DAGs with cycles, unknown deps, missing
acceptance criteria or unsafe paths are rejected before anything touches SQLite.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Literal, TypedDict

from pydantic import BaseModel, Field, field_validator

from ..contract import RequirementContract, extract_contract, validate_contract
from ..contract_verifier import audit_plan, function_names
from ..domain import TaskSpec
from ..llm import LLMClient
from ..repository import find_cycle
from .prompts import ARCHITECT_SYSTEM, MANAGER_SYSTEM

UNSAFE_PATH = re.compile(r"(^|[\s'\"`])(/|~|\.\./)|\.env\b|\.ssh\b|id_rsa|Keychain", re.IGNORECASE)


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
        """Every completion criterion with its check; criteria without one are manual."""
        by = {c.criterion: c for c in self.acceptance_checks}
        out = list(self.acceptance_checks)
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
        for d in t.dependencies:
            if d not in known:
                problems.append(f"{t.key}: unknown dependency {d}")
        for f in t.files:
            if UNSAFE_PATH.search(f):
                problems.append(f"{t.key}: unsafe path {f!r}")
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


def existing_code_context(root: Path | None, contract: RequirementContract) -> str:
    """Tell the planner which functions already exist in the requested files.

    Without this the Architect happily writes "implement sentence_count" for a file
    that already contains it, and the Developer changes the function to satisfy the
    wording. The contract then rejects the rework.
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
    if not rows:
        return ""
    return (
        "Existing files and functions named by the request. Preserve them exactly; a task "
        "may add missing functions, but must not recreate files or reimplement/modify these "
        "unless the request explicitly allows it:\n" + "\n".join(rows)
    )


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
