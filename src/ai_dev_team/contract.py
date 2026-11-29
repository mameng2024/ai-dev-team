"""Immutable requirements contract extracted from the user request.

Explicit file paths, code symbols and verification commands in a request are hard
requirements. The Manager and Architect may refine implementation details, but they
must not rename or relocate those items. This module makes that promise machine
checkable instead of relying on a prompt.
"""
from __future__ import annotations

import re
import shlex
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

PATH_SUFFIXES = (
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java", ".kt",
    ".swift", ".rb", ".php", ".cs", ".c", ".h", ".cpp", ".hpp", ".sh", ".sql",
    ".html", ".css", ".scss", ".json", ".yaml", ".yml", ".toml", ".md",
)

_PATH_RE = re.compile(
    r"(?<![\w/])((?:[\w.-]+/)+[\w.-]+\.(?:" + "|".join(s.lstrip(".") for s in PATH_SUFFIXES)
    + r"))"
)
_BACKTICK_RE = re.compile(r"`([^`\n]+)`")
# The request is prose, not code: users often type a full-width （ with a Chinese IME,
# and a name can sit right after a Chinese character (加to_json(text)).  Only the name
# itself must be a valid ASCII Python identifier.
_CALL_RE = re.compile(r"(?<![A-Za-z0-9_.])([A-Za-z_][A-Za-z0-9_]*)\s*[(（]")
_CONSTRAINT_RE = re.compile(
    r"(不要|不得|不能|禁止|必须|do not|must not|without changing)", re.IGNORECASE)
_COMMAND_RE = re.compile(
    r"\b(?:python3?|pytest|npm|pnpm|yarn|npx|cargo|go|swift|xcodebuild|make|uv|poetry"
    r"|bundle|rake|dotnet|mvn|gradle)\b[A-Za-z0-9_./:=@+\-\s]*"
)
_IGNORED_CALLS = {
    "if", "for", "while", "print", "str", "int", "float", "dict", "list", "set",
    "tuple", "json", "unittest", "pytest", "python", "python3", "assert", "return",
    "def", "class", "test", "main", "get", "put", "post", "delete", "len", "range",
    "open", "read", "write", "run", "loads", "dumps",
}


class RequirementContract(BaseModel):
    """The part of a request that must survive planning unchanged."""

    request: str
    artifacts: list[str] = Field(default_factory=list)
    symbols: dict[str, list[str]] = Field(default_factory=dict)
    unbound_symbols: list[str] = Field(default_factory=list)
    commands: list[list[str]] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)

    def has_hard_contract(self) -> bool:
        return bool(self.artifacts or self.symbols or self.unbound_symbols or self.commands)


def _dedupe(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _norm_path(raw: str) -> str | None:
    """Normalise one explicit repo-relative path; ignore anything outside the repo."""
    raw = raw.strip().strip("`\".,;:，。；：、）)]】")
    if not raw or raw.startswith(("/", "~", "../")):
        return None
    raw = raw.replace("\\", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    if not raw or ".." in Path(raw).parts:
        return None
    if not any(raw.endswith(suffix) for suffix in PATH_SUFFIXES):
        return None
    if not re.fullmatch(r"[\w./-]+", raw):
        return None
    return raw


def _paths_in(text: str) -> list[str]:
    found: list[str] = []
    for m in _PATH_RE.finditer(text):
        path = _norm_path(m.group(1))
        if path:
            found.append(path)
    for token in _BACKTICK_RE.findall(text):
        token = token.strip()
        if "/" not in token and not any(token.endswith(s) for s in PATH_SUFFIXES):
            continue
        path = _norm_path(token)
        if path:
            found.append(path)
    return _dedupe(found)


def _calls_in(text: str) -> list[str]:
    out: list[str] = []
    for m in _CALL_RE.finditer(text):
        name = m.group(1)
        if name in _IGNORED_CALLS or name.startswith("_"):
            continue
        out.append(name)
    return _dedupe(out)


_CMD_LABEL_RE = re.compile(
    r"(?:验收|验证|运行|执行|测试命令|命令|acceptance|verify|verification|run|command)"
    r"\s*[:：]\s*(.+)", re.IGNORECASE)


def _command_candidates(text: str) -> list[str]:
    """Places where a request states a command, not prose that happens to say "make"/"go".

    Accepted: `backticked` text, the text after a label such as 验收： or run:, and a line
    that itself starts with the program name.
    """
    out: list[str] = list(_BACKTICK_RE.findall(text))
    for line in text.splitlines():
        line = line.strip().lstrip("-*• ").strip()
        out.extend(m.group(1) for m in _CMD_LABEL_RE.finditer(line))
        out.append(line)
    return out


def _commands_in(text: str) -> list[list[str]]:
    out: list[list[str]] = []
    for candidate in _command_candidates(text):
        m = _COMMAND_RE.match(candidate.strip())
        if not m:
            continue
        raw = m.group(0).strip()
        try:
            argv = shlex.split(raw)
        except ValueError:
            continue
        if len(argv) >= 2 and argv not in out:
            out.append(argv)
    return out


def extract_contract(request: str) -> RequirementContract:
    """Extract explicit paths, symbols, commands and constraints from a request.

    The parser is deliberately deterministic for the hard parts: a model must not be
    allowed to silently normalize a path or function name that the user wrote.
    """
    lines = [ln.strip().lstrip("-*• ").strip() for ln in request.splitlines()
             if ln.strip()]
    symbols: dict[str, list[str]] = {}
    unbound: list[str] = []
    artifacts: list[str] = []
    last_artifacts: list[str] = []
    for line in lines:
        line_artifacts = _paths_in(line)
        line_calls = _calls_in(line)
        artifacts.extend(line_artifacts)
        if line_artifacts:
            last_artifacts = line_artifacts
            for art in line_artifacts:
                symbols.setdefault(art, []).extend(line_calls)
        elif line_calls and last_artifacts:
            for art in last_artifacts:
                symbols.setdefault(art, []).extend(line_calls)
        else:
            unbound.extend(line_calls)

    artifacts = _dedupe(artifacts)
    clean_symbols: dict[str, list[str]] = {}
    bound: set[str] = set()
    for art, names in symbols.items():
        if art not in artifacts:
            continue
        names = _dedupe(names)
        if names:
            clean_symbols[art] = names
            bound.update(names)
    unbound = [name for name in _dedupe(unbound) if name not in bound]
    constraints = _dedupe(ln for ln in lines if _CONSTRAINT_RE.search(ln))
    return RequirementContract(
        request=request,
        artifacts=artifacts,
        symbols=clean_symbols,
        unbound_symbols=unbound,
        commands=_commands_in(request),
        constraints=constraints,
    )


def _word(name: str) -> re.Pattern[str]:
    return re.compile(r"(?<![\w])" + re.escape(name) + r"(?![\w])")


def _task_text(task: Any) -> str:
    parts = [getattr(task, "title", ""), getattr(task, "description", "")]
    parts.extend(getattr(task, "acceptance_criteria", []) or [])
    return "\n".join(str(p) for p in parts)


def _module_conflicts(root: Path, artifact: str) -> list[str]:
    """Detect package/file conflicts that make the requested path impossible."""
    conflicts: list[str] = []
    parts = Path(artifact).parts
    for i in range(1, len(parts)):
        parent = Path(*parts[:i])
        candidate = parent.with_suffix(".py")
        if (root / candidate).is_file():
            conflicts.append(
                f"{artifact}: cannot be created while {candidate.as_posix()} is a file; "
                "plan an explicit migration to a package or ask the user for clarification"
            )
    target = root / artifact
    if target.exists() and not target.is_file():
        conflicts.append(f"{artifact}: exists but is not a regular file")
    return conflicts


def validate_contract(tasks: Iterable[Any], contract: RequirementContract,
                      project_root: Path | None = None) -> list[str]:
    """Return plan problems caused by dropping or renaming explicit requirements."""
    tasks = list(tasks)
    if not contract.has_hard_contract():
        return []
    problems: list[str] = []

    def add(message: str) -> None:
        if message not in problems:
            problems.append(message)

    for artifact in contract.artifacts:
        owners = [t for t in tasks if artifact in (getattr(t, "files", []) or [])]
        if not owners:
            add(f"required artifact is missing from every task files: {artifact}")
        if project_root is not None:
            for message in _module_conflicts(Path(project_root), artifact):
                add(message)

    for artifact, names in contract.symbols.items():
        owners = [t for t in tasks if artifact in (getattr(t, "files", []) or [])]
        if not owners:
            continue
        text = "\n".join(_task_text(t) for t in owners)
        for name in names:
            if not _word(name).search(text):
                add(f"required symbol is missing from the task owning {artifact}: {name}")

    for name in contract.unbound_symbols:
        if not any(_word(name).search(_task_text(t)) for t in tasks):
            add(f"required symbol is missing from every task: {name}")

    return problems
