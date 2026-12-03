"""Executor registry: the single place that knows which code executors exist.

Adding a backend (omp, Claude Code, ...) means one new entry here plus a class
that satisfies the CodeExecutor protocol in executors/__init__.py; callers and
the settings page only ever see registry names.
"""
from __future__ import annotations

import shutil

_META: dict[str, dict] = {
    "opencode": {"title": "OpenCode", "internal": False},
    "omp": {"title": "omp (oh-my-pi)", "internal": False},
    "dry-run": {"title": "Dry Run（仅测试）", "internal": True},
}


def list_executors(opencode_bin: str = "opencode", omp_bin: str = "omp") -> list[dict]:
    """Registry entries with on-this-machine availability, for the settings page."""
    out: list[dict] = []
    for name, meta in _META.items():
        planned = bool(meta.get("planned"))
        if name in ("opencode", "omp"):
            binary = opencode_bin if name == "opencode" else omp_bin
            path = shutil.which(binary)
            out.append({"name": name, "title": meta["title"],
                        "internal": meta["internal"], "planned": planned,
                        "available": path is not None,
                        "detail": path or f"未在 PATH 中找到 {binary}"})
        elif planned:
            path = shutil.which(name)
            out.append({"name": name, "title": meta["title"],
                        "internal": meta["internal"], "planned": True,
                        "available": False,
                        "detail": ("本机已装，适配器待接入" if path
                                   else "未在本机检测到，适配器待接入")})
        else:
            out.append({"name": name, "title": meta["title"],
                        "internal": meta["internal"], "planned": planned,
                        "available": True, "detail": ""})
    return out


def create_executor(name: str, *args, **kwargs):
    """Build the executor registered under ``name`` (CodeExecutor protocol)."""
    if name == "opencode":
        from .opencode import OpenCodeExecutor

        return OpenCodeExecutor(*args, **kwargs)
    if name == "omp":
        from .omp import OmpExecutor

        return OmpExecutor(*args, **kwargs)
    if name == "dry-run":
        from . import DryRunExecutor

        allowed = {k: v for k, v in kwargs.items() if k in ("delay", "fail_ids")}
        return DryRunExecutor(*args, **allowed)
    raise KeyError(f"unknown executor '{name}'")
