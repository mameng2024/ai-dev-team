"""Deterministic contract verification, independent of any model verdict."""
from __future__ import annotations

import ast
import json
import re
import shlex
import subprocess
import sys
import time
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from .contract import RequirementContract
from .domain import TaskSpec, allowed_files
from .tester import resolve_command, scrubbed_env, workspace_env

_MODULE_RE = re.compile(r"^[A-Za-z_]\w*(\.[A-Za-z_]\w*)*$")


class ContractCheck(BaseModel):
    name: str
    kind: Literal["path", "symbol", "command", "scope", "constraint"]
    passed: bool
    detail: str = ""


class ContractReport(BaseModel):
    task_id: str | None = None
    passed: bool = True
    checks: list[ContractCheck] = Field(default_factory=list)

    def failures(self) -> list[str]:
        return [f"Contract check failed: {c.name}: {c.detail}".rstrip()
                for c in self.checks if not c.passed]


def _module_name(path: str) -> str | None:
    p = Path(path)
    if p.suffix != ".py":
        return None
    parts = list(p.with_suffix("").parts)
    if parts and parts[0] in {"src", "lib"}:
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    name = ".".join(parts)
    return name if _MODULE_RE.match(name) else None


def _safe_relative(path: str) -> bool:
    p = Path(path)
    return bool(path) and not p.is_absolute() and ".." not in p.parts


_PLAN_NEW = re.compile(
    r"(?i)\b(?:implement|create|build|reimplement|rewrite|add)\b|新建|创建|实现|重写|新增")
_PLAN_CREATE = re.compile(r"(?i)\b(?:create|new file|from scratch)\b|新建|创建")
_PLAN_FILE = re.compile(r"(?i)\.py\b|\bfile\b|\bmodule\b|文件|模块")
_PLAN_MODIFY = re.compile(r"(?i)\b(?:modify|change|refactor|update|rewrite)\b|修改|重构|更新")
_PLAN_FIX = re.compile(r"(?i)\b(?:fix|repair|debug|resolve)\b|修复|修正|调试|解决")
_VERIFY_TASK = re.compile(
    r"(?i)\b(?:verify|validate|check|confirm|ensure|inspect|review|"
    r"verification|audit|sign[- ]?off)\b|"
    # v10.45 (T110): "Run full regression suite" must classify as verification.
    # The old alternation only knew "test suite", so a regression-suite title
    # fell through to the Developer path and hit the empty-diff gate.
    r"\b(?:run|execute)\b[^.\n]{0,40}\b(?:tests?|test suite|regression suite|checks?|suite)\b|"
    r"验证|检查|确认|核对|验收|审核|审查|运行.{0,20}(?:测试|回归套件)")
_EDIT_TASK = re.compile(
    r"(?i)\b(?:implement|create|build|add|write|fix|repair|modify|change|refactor|"
    r"update|rewrite|remove|delete)\b|"
    r"实现|新建|创建|新增|编写|修复|修改|重构|更新|删除|"
    # Development intent that is common in Chinese task titles. Without these, a task
    # whose title merely mentions 验收/确认 (e.g. "分离验收与发布证据视图") was treated as
    # a read-only verification task and skipped its Developer, tests and Reviewer.
    r"增加|扩展|扩充|重排|重整|重组|分组|分离|拆分|展示|呈现|显示|"
    r"改造|迁移|接入|补充|完善|调整|优化|支持|引入|替换|移入|改为|梳理")
_PLAN_PRESERVE = re.compile(
    r"(?i)\b(?:preserve|keep|retain|existing|unchanged)\b|不要修改|不修改|不能修改|不改动|保留|保持|原样")


@lru_cache(maxsize=512)
def _function_names_cached(source: str) -> tuple[str, ...]:
    # Content-addressed: a changed file (or base SHA) produces a new cache entry, so a
    # stale audit never survives a commit while repeated scans of the same worktree hit.
    return tuple(sorted(_functions(source)))


def function_names(source: str) -> list[str]:
    """Public inventory helper for plans, audits and developer prompts."""
    return list(_function_names_cached(source))


@lru_cache(maxsize=512)
def _function_bodies_cached(source: str) -> tuple[tuple[str, str], ...]:
    # Content-addressed like _function_names_cached: repeat audits of an unchanged
    # file skip the AST walk; a changed file is a new key.
    return tuple(_functions(source).items())


_REF_TTL_S = 10.0
_ref_sha_cache: dict[tuple[str, str], tuple[float, str]] = {}


def _base_sha(workspace: Path, ref: str) -> str:
    """Resolve a branch/tag to a sha, cached briefly so a moved base is noticed."""
    key = (str(workspace), ref)
    now = time.monotonic()
    hit = _ref_sha_cache.get(key)
    if hit is not None and now - hit[0] < _REF_TTL_S:
        return hit[1]
    proc = subprocess.run(
        ["git", "-C", str(workspace), "rev-parse", "--verify", ref],
        capture_output=True, text=True, check=False, timeout=30)
    if proc.returncode != 0:
        raise RuntimeError(f"git rev-parse {ref} failed: {proc.stderr.strip()}")
    sha = proc.stdout.strip()
    _ref_sha_cache[key] = (now, sha)
    return sha


@lru_cache(maxsize=512)
def _base_source_cached(workspace: str, sha: str, path: str) -> str | None:
    """File at an immutable sha; None when the path is new at that commit.

    Keyed by sha, not by branch: the content cannot change under a fixed sha, and a
    moved base branch resolves to a new sha (see _base_sha) and misses this cache.
    """
    proc = subprocess.run(
        ["git", "-C", workspace, "show", f"{sha}:{path}"],
        capture_output=True, text=True, check=False, timeout=30)
    if proc.returncode == 0:
        return proc.stdout
    if "does not exist" in proc.stderr or "exists on disk, but not in" in proc.stderr:
        return None
    raise RuntimeError(f"git show {sha}:{path} failed: {proc.stderr.strip()}")


def _planned_module(path: str) -> list[str] | None:
    p = Path(path)
    if p.suffix != ".py" or path.startswith("tests/") or p.name.startswith("test_"):
        return None
    parts = list(p.with_suffix("").parts)
    if parts and parts[0] in {"src", "lib"}:
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return parts or None


def _existing_top_level(root: Path) -> dict[str, Path]:
    """Top-level importable names already present under root, src/ and lib/."""
    existing: dict[str, Path] = {}
    for base in (root, root / "src", root / "lib"):
        if not base.is_dir():
            continue
        for child in sorted(base.iterdir()):
            if child.is_dir() and (child / "__init__.py").is_file():
                existing.setdefault(child.name, child)
            elif child.suffix == ".py" and child.name != "__init__.py":
                existing.setdefault(child.stem, child)
    return existing


def module_layout_conflicts(workspace: Path, tasks: list[TaskSpec]) -> list[str]:
    """Reject planned modules that duplicate or shadow an existing import name.

    calc-demo produced ``src/calc.py`` while ``calc/`` was already a package. Tests
    importing ``calc.ops`` then failed with "calc is not a package", and the pre-test
    blamed the Git baseline. Catch the ambiguous layout while planning instead.
    """
    root = Path(workspace)
    existing = _existing_top_level(root)
    problems: list[str] = []
    for task in tasks:
        files = (list(getattr(task, "owned_files", None) or ())
                 or list(getattr(task, "files", None) or ())
                 or list(getattr(task, "contract_refs", []) or []))
        for path in files:
            parts = _planned_module(path)
            if not parts:
                continue
            planned = Path(path)
            if (root / planned).exists():
                continue  # extending an existing file is not a conflict
            other = existing.get(parts[0])
            if other is None:
                continue
            rel_other = other.relative_to(root)
            if other.is_dir() and (planned == rel_other or rel_other in planned.parents):
                continue  # a new file inside the existing package is fine
            kind = "package" if other.is_dir() else "module"
            problems.append(
                f"{path}: planned module shadows the existing {kind} "
                f"{rel_other.as_posix()}; extend the existing file instead of creating "
                f"a second module named {parts[0]}")
    return list(dict.fromkeys(problems))


def audit_plan(workspace: Path, contract: RequirementContract,
               tasks: list[TaskSpec]) -> list[str]:
    """Reject plans that ask a task to recreate code which already exists.

    The Architect gets the inventory too, but a model can still write "implement
    sentence_count" for a function already on the integration branch. This check runs
    before any task is saved, so the plan is refined instead of failing during rework.
    """
    root = Path(workspace)
    problems: list[str] = module_layout_conflicts(root, tasks)

    def task_files(task: TaskSpec) -> list[str]:
        return (getattr(task, "owned_files", None)
                or getattr(task, "files", None)
                or getattr(task, "contract_refs", []))

    def task_text(task: TaskSpec) -> str:
        return "\n".join([task.title, task.description, *task.acceptance_criteria])

    def test_task(task: TaskSpec, files: list[str]) -> bool:
        return (any(_is_test_artifact(path) for path in files)
                and bool(re.search(r"(?i)test|测试", task_text(task))))

    for artifact in contract.artifacts:
        if artifact.startswith("tests/") or Path(artifact).name.startswith("test_"):
            continue
        target = root / artifact
        if not target.is_file():
            continue
        try:
            existing = set(function_names(target.read_text(encoding="utf-8")))
        except (OSError, SyntaxError, UnicodeDecodeError):
            existing = set()
        wanted = existing & set(contract.symbols.get(artifact, []))
        for task in tasks:
            files = task_files(task)
            if artifact not in files:
                continue
            text = task_text(task)
            if (_PLAN_CREATE.search(text) and _PLAN_FILE.search(text)
                    and not _PLAN_PRESERVE.search(text)):
                problems.append(
                    f"{artifact} already exists; the task must extend it and preserve "
                    "existing code, not create it")
                continue
            if test_task(task, files):
                continue
            if not wanted or not _PLAN_NEW.search(text) or _PLAN_PRESERVE.search(text):
                continue
            names = ", ".join(sorted(wanted))
            problems.append(
                f"{artifact}: {names} already exist; the task must preserve them and "
                "describe only the missing functions")

    # A task can avoid the wording check by saying "verify" or nothing at all. If all
    # of its required functions are already present, it has no implementation work left.
    # Verification and repair tasks are exceptions: checking or fixing existing code is
    # real work even when every symbol imports.
    for task in tasks:
        files = task_files(task)
        if not files or test_task(task, files) or is_verification_task(task):
            continue
        text = task_text(task)
        if _PLAN_FIX.search(text):
            continue
        if _PLAN_MODIFY.search(text) and not _PLAN_CREATE.search(text):
            continue  # an explicitly requested modification is real work
        required = {name for path in files for name in contract.symbols.get(path, [])}
        if not required:
            continue
        present: set[str] = set()
        complete = True
        for path in files:
            target = root / path
            if not target.is_file():
                complete = False
                break
            if _is_test_artifact(path) or not path.endswith(".py"):
                continue
            try:
                present.update(function_names(target.read_text(encoding="utf-8")))
            except (OSError, SyntaxError, UnicodeDecodeError):
                complete = False
                break
        if complete and required <= present:
            key = getattr(task, "key", getattr(task, "id", "task"))
            names = ", ".join(sorted(required))
            problems.append(
                f"{key}: every required function already exists in {', '.join(files)} "
                f"({names}); remove this task or add a missing function")

    return problems


def _is_test_artifact(path: str) -> bool:
    return path.startswith("tests/") or Path(path).name.startswith("test_")

def _top_level_names(source: str) -> set[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".")[0])
    return names


def contract_test_import_problems(workspace: Path, contract: RequirementContract) -> list[str]:
    """Tests must import the contract module, not a same-named root module.


    A request for ``textstats/report.py`` is not satisfied by a root ``report.py``;

    ``from report import to_json`` in a test silently exercises the wrong file. The

    test suite can pass while the requested package API is broken.

    """
    root = Path(workspace)
    modules: dict[str, str] = {}
    for path in contract.artifacts:
        if not path.endswith(".py") or _is_test_artifact(path):
            continue
        module = _module_name(path)
        if module:
            modules[module] = path
    if not modules:
        return []
    bare = {module.rsplit(".", 1)[-1]: module
            for module in modules if "." in module}

    candidates: list[str] = [p for p in contract.artifacts if _is_test_artifact(p)]
    test_dir = root / "tests"
    if test_dir.is_dir():
        candidates += [p.relative_to(root).as_posix() for p in test_dir.rglob("test_*.py")]
    problems: list[str] = []
    for rel in dict.fromkeys(candidates):
        target = root / rel
        if not target.is_file():
            continue
        try:
            tree = ast.parse(target.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if module in modules:
                    source = (root / modules[module]).read_text(encoding="utf-8")
                    allowed = _top_level_names(source)
                    for alias in node.names:
                        if alias.name != "*" and alias.name not in allowed:
                            problems.append(
                                f"{rel}: imports `{alias.name}` from `{module}`, but "
                                "that module does not define it")
                elif module in bare:
                    qualified = bare[module]
                    problems.append(
                        f"{rel}: imports bare `{module}`, which resolves to "
                        f"{module}.py at the repository root instead of the contract "
                        f"module `{qualified}`")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in bare:
                        qualified = bare[alias.name]
                        problems.append(
                            f"{rel}: imports bare `{alias.name}`, which resolves to "
                            f"{alias.name}.py at the repository root instead of the "
                            f"contract module `{qualified}`")
    return list(dict.fromkeys(problems))


def task_text(task: TaskSpec) -> str:
    return "\n".join([task.title, task.description, *task.acceptance_criteria])


def is_verification_task(task: TaskSpec) -> bool:
    """A task that checks existing work instead of editing the repository.

    The title decides first: acceptance criteria often say "do not modify existing
    functions", which must not turn a verification task into an implementation task.
    """
    if _VERIFY_TASK.search(task.title) and not _EDIT_TASK.search(task.title):
        return True
    text = task_text(task)
    return bool(_VERIFY_TASK.search(text)) and not bool(_EDIT_TASK.search(text))


def obsolete_reason(task: TaskSpec, workspace: Path) -> str | None:
    """Explain why a task no longer has work to do, or return None.

    A plan is a snapshot. By the time a task is claimed, an earlier task may already
    have added the same functions to the integration branch. Re-checking at dispatch
    prevents a stale task from spending a model call and then failing unchanged-functions.
    """
    required = list(dict.fromkeys(task.required_symbols))
    files = list(task.owned_files) or list(task.contract_refs)
    if not required or not files:
        return None
    text = task_text(task)
    if is_verification_task(task):
        return None  # checking existing code is real work; it is not a duplicate task
    if not _PLAN_NEW.search(text):
        return None  # fixes, reviews and other non-additive work still have a purpose
    if any(_is_test_artifact(path) for path in files) and re.search(r"(?i)test|测试", text):
        return None  # the task may still need to write tests for existing code
    present: set[str] = set()
    for path in files:
        if _is_test_artifact(path) or not path.endswith(".py"):
            continue
        target = Path(workspace) / path
        if not target.is_file():
            return None  # a missing file is still work
        try:
            present.update(function_names(target.read_text(encoding="utf-8")))
        except (OSError, SyntaxError, UnicodeDecodeError):
            return None
    missing = [name for name in required if name not in present]
    if missing:
        return None
    return ("required functions already exist in the integration worktree: "
            + ", ".join(required))


def _functions(source: str) -> dict[str, str]:
    """Qualified top-level functions/methods, by AST, for the no-edit constraint."""
    tree = ast.parse(source)
    found: dict[str, str] = {}

    def visit(body, prefix=""):
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found[prefix + node.name] = ast.dump(node, include_attributes=False)
            elif isinstance(node, ast.ClassDef):
                visit(node.body, prefix + node.name + ".")

    visit(tree.body)
    return found


class ContractVerifier:
    def __init__(self, timeout_s: int = 300, python: str | None = None):
        self.timeout_s = timeout_s
        self.python = python or sys.executable

    def _path_check(self, workspace: Path, path: str) -> ContractCheck:
        ok = _safe_relative(path) and (workspace / path).is_file()
        detail = "" if ok else "file is missing or outside the workspace"
        return ContractCheck(name=f"path:{path}", kind="path", passed=ok, detail=detail)

    def _symbol_check(self, workspace: Path, artifact: str,
                      names: list[str]) -> ContractCheck:
        module = _module_name(artifact)
        label = f"symbols:{artifact}"
        if module is None:
            return ContractCheck(name=label, kind="symbol", passed=False,
                                 detail="only Python module symbols can be imported")
        root = Path(artifact).parts[0] if Path(artifact).parts[0] in {"src", "lib"} else "."
        code = (
            "import importlib, json, sys\n"
            f"sys.path.insert(0, {str(root)!r})\n"
            f"m = importlib.import_module({module!r})\n"
            f"missing = [n for n in {names!r} if not callable(getattr(m, n, None))]\n"
            "print(json.dumps({'missing': missing}))\n"
        )
        probe = resolve_command(["python3", "-c", code], workspace, scrubbed_env())
        if self.python and not Path(probe[0]).is_absolute():
            probe = [self.python, "-c", code]
        try:
            proc = subprocess.run(
                probe, cwd=workspace, env=workspace_env(workspace, scrubbed_env()),
                capture_output=True, text=True, timeout=60, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return ContractCheck(name=label, kind="symbol", passed=False, detail=str(exc))
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-8:]
            detail = "import failed: " + " | ".join(tail)
            if "is not a package" in detail:
                detail += (" (a module file shadows the package; merge the project branch "
                           "into the integration branch before retrying)")
            return ContractCheck(name=label, kind="symbol", passed=False, detail=detail)
        try:
            missing = json.loads(proc.stdout.strip().splitlines()[-1])["missing"]
        except (ValueError, KeyError, IndexError):
            return ContractCheck(name=label, kind="symbol", passed=False,
                                 detail="could not read import probe output")
        return ContractCheck(name=label, kind="symbol", passed=not missing,
                             detail=("missing: " + ", ".join(missing)) if missing else "")

    def _unchanged_check(self, workspace: Path, path: str,
                         base_ref: str) -> ContractCheck:
        label = f"unchanged-functions:{path}"
        try:
            sha = _base_sha(workspace, base_ref)
            old = _base_source_cached(str(workspace), sha, path)
        except (OSError, subprocess.TimeoutExpired, RuntimeError) as exc:
            return ContractCheck(name=label, kind="constraint", passed=False, detail=str(exc))
        if old is None:
            return ContractCheck(name=label, kind="constraint", passed=True,
                                 detail="new file; no existing functions")
        try:
            before = dict(_function_bodies_cached(old))
            after = dict(_function_bodies_cached(
                (workspace / path).read_text(encoding="utf-8")))
        except (OSError, SyntaxError, UnicodeDecodeError) as exc:
            return ContractCheck(name=label, kind="constraint", passed=False,
                                 detail=f"cannot compare functions: {exc}")
        changed = sorted(name for name, source in before.items()
                         if after.get(name) != source)
        return ContractCheck(name=label, kind="constraint", passed=not changed,
                             detail=("existing function modified: " + ", ".join(changed) +
                                     "; restore it exactly and add only new functions")
                             if changed else "")

    def verify_task(self, workspace: Path, task: TaskSpec,
                    contract: RequirementContract,
                    diff_files: list[str] | None = None,
                    base_ref: str | None = None) -> ContractReport:
        checks: list[ContractCheck] = []
        # Path checks run only over the task's real files: .gitignore is in
        # the allowed set (see allowed_files) but a repo without one is not
        # a contract failure — the Developer only creates it when needed.
        real_owned = list(task.owned_files) or list(task.contract_refs)
        owned = allowed_files(task)
        for path in real_owned:
            checks.append(self._path_check(workspace, path))
        for artifact in task.contract_refs or [f for f in owned if f in contract.artifacts]:
            names = contract.symbols.get(artifact, [])
            if names:
                checks.append(self._symbol_check(workspace, artifact, names))
        if base_ref and any(
                any(word in c for word in ("现有函数", "已有函数"))
                or "existing function" in c.lower()
                for c in contract.constraints):
            for path in owned:
                if path.endswith(".py") and (workspace / path).is_file():
                    checks.append(self._unchanged_check(workspace, path, base_ref))
        if diff_files and owned:
            allowed = set(owned)
            extra = sorted({f for f in diff_files if f not in allowed})
            checks.append(ContractCheck(
                name="changed-files-scope", kind="scope", passed=not extra,
                detail=("outside owned files: " + ", ".join(extra) +
                        "; fix it one of three ways: add the file to .gitignore, "
                        "move the default write path out of the repo, or ask the "
                        "Manager to add it to the task's owned files. Just deleting "
                        "it does not work — the acceptance commands will create it "
                        "again.") if extra else "",
            ))
        import_problems = contract_test_import_problems(workspace, contract)
        if import_problems:
            checks.append(ContractCheck(
                name="test-imports", kind="scope", passed=False,
                detail="; ".join(import_problems),
            ))
        passed = all(c.passed for c in checks)
        return ContractReport(task_id=task.id, passed=passed, checks=checks)

    def command_checks(self, workspace: Path,
                       contract: RequirementContract) -> list[ContractCheck]:
        """Run the contract's commands; pass/fail is by exit code only.

        A passing command records its bounded stdout tail as detail (T092: the
        Reviewer kept demanding the CLI output because a passing check
        contributed nothing but PASS). Failure detail is unchanged.
        """
        from .acceptance import unsafe_command

        checks: list[ContractCheck] = []
        for argv in contract.commands:
            label = "command:" + shlex.join(argv)
            why = unsafe_command(argv, root=workspace)
            if why:
                checks.append(ContractCheck(name=label, kind="command", passed=False,
                                            detail=why))
                continue
            cmd = resolve_command(argv, workspace)
            try:
                proc = subprocess.run(
                    cmd, cwd=workspace, env=workspace_env(workspace, scrubbed_env()),
                    capture_output=True, text=True, timeout=self.timeout_s, check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                checks.append(ContractCheck(name=label, kind="command", passed=False,
                                            detail=str(exc)))
                continue
            tail = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip().splitlines()[-15:]
            if proc.returncode == 0:
                detail = " | ".join(tail)
            else:
                detail = f"exit {proc.returncode}: " + " | ".join(tail)
            checks.append(ContractCheck(
                name=label, kind="command", passed=proc.returncode == 0, detail=detail,
            ))
        return checks

    def verify_plan(self, workspace: Path,
                    contract: RequirementContract) -> ContractReport:
        checks: list[ContractCheck] = []
        for artifact in contract.artifacts:
            checks.append(self._path_check(workspace, artifact))
        for artifact, names in contract.symbols.items():
            if names:
                checks.append(self._symbol_check(workspace, artifact, names))
        checks.extend(self.command_checks(workspace, contract))
        import_problems = contract_test_import_problems(workspace, contract)
        if import_problems:
            checks.append(ContractCheck(
                name="test-imports", kind="scope", passed=False,
                detail="; ".join(import_problems),
            ))
        passed = all(c.passed for c in checks)
        return ContractReport(passed=passed, checks=checks)