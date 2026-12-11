"""Уборка рабочих копий git по критерию /clean-mac (его audit.py) + «не рабочая папка запущенного процесса»."""
from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any, Callable, Dict, List, Set

from common import Ctx, git, git_ok, run


def load_audit(ctx: Ctx):
    """Модуль ~/.claude/tools/clean-mac/audit.py (критерий — один на оба инструмента)."""
    path = Path(ctx.cfg["clean_mac"]) / "audit.py"
    spec = importlib.util.spec_from_file_location("clean_mac_audit", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"нет {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def busy_dirs() -> Set[str]:
    """Рабочие папки всех запущенных процессов (lsof -d cwd): простаивающая сессия Claude тоже здесь."""
    out = run(["/usr/sbin/lsof", "-n", "-d", "cwd", "-Fn"], timeout=60).stdout
    return {line[1:] for line in out.split("\n") if line.startswith("n/")}


def is_busy(path: str, busy: Set[str]) -> bool:
    """Папка — рабочая папка процесса или папка выше неё."""
    real = str(Path(path).resolve())
    return any(b == real or b.startswith(real + "/") for b in busy)


def plan(repos: List[Path], worktrees_of: Callable[[Path], List[Dict[str, Any]]], busy: Set[str]
         ) -> Dict[str, List[Dict[str, Any]]]:
    """{"remove": [...], "keep": [...]} по всем репозиториям с дополнительными рабочими копиями."""
    out: Dict[str, List[Dict[str, Any]]] = {"remove": [], "keep": []}
    for repo in repos:
        if git(repo, "worktree", "list").count("\n") < 1:
            continue
        for wt in worktrees_of(repo):
            wt = dict(wt, repo=str(repo))
            if wt.get("verdict") == "candidate" and is_busy(wt["path"], busy):
                wt["verdict"] = "keep"
                wt.setdefault("reasons", []).append("рабочая папка запущенного процесса (открытая сессия?)")
            out["remove" if wt.get("verdict") == "candidate" else "keep"].append(wt)
    return out


def remove(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """git worktree remove БЕЗ --force (git сам откажется, если в копии что-то есть); ветки не трогаются."""
    done = []
    for wt in items:
        repo = Path(wt["repo"])
        ok = git_ok(repo, "worktree", "remove", wt["path"])
        done.append(dict(wt, removed=ok))
    for repo in {Path(w["repo"]) for w in items}:
        git(repo, "worktree", "prune")
    return done
