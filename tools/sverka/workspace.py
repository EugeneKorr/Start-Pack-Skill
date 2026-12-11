"""Копии репозитория: выгрузка дерева для модели (без .git), сбор её правок патчами, публикация ветки.

Модель работает в простой папке без .git: Bash ей не дан, а файлы git в рабочей копии она могла бы
переписать. Изменения считаются через временный индекс (GIT_INDEX_FILE) против origin.
"""
from __future__ import annotations

import shutil
from pathlib import Path
from typing import Dict, List, Optional

from common import Ctx, child_env, git, git_ok, run


def _git_tree(repo: Path, folder: Path, index: Path, *args: str, input_text: Optional[str] = None):
    env = child_env()
    env["GIT_INDEX_FILE"] = str(index)
    return run(["git", "-c", "core.quotePath=false", f"--git-dir={repo / '.git'}", f"--work-tree={folder}", *args],
               input_text=input_text, env=env, timeout=600)


def safe_rmtree(ctx: Ctx, path: Path) -> None:
    """Удаляет только папки внутри ctx.tmp (собственные временные копии сверки)."""
    path = path.resolve()
    tmp = ctx.tmp.resolve()
    if tmp not in path.parents:
        raise RuntimeError(f"отказ удалять вне {tmp}: {path}")
    shutil.rmtree(path, ignore_errors=True)


def export_tree(ctx: Ctx, repo: Path, ref: str, name: str) -> Path:
    """Дерево ref в ctx.tmp/<name> — обычная папка без .git; индекс рядом (<name>.index)."""
    folder = ctx.tmp / name
    if folder.exists():
        safe_rmtree(ctx, folder)
    folder.mkdir(parents=True)
    index = ctx.tmp / f"{name}.index"
    index.unlink(missing_ok=True)
    if _git_tree(repo, folder, index, "read-tree", ref).returncode != 0:
        raise RuntimeError(f"read-tree {ref} не удался")
    if _git_tree(repo, folder, index, "checkout-index", "-a", "-f").returncode != 0:
        raise RuntimeError("checkout-index не удался")
    return folder


def collect_patches(ctx: Ctx, repo: Path, ref: str, folder: Path) -> Dict[str, str]:
    """Правки модели против ref: {путь: патч}; папку материалов .sverka/ перед этим удаляет."""
    mat = folder / ".sverka"
    if mat.exists():
        safe_rmtree(ctx, mat)
    index = ctx.tmp / f"{folder.name}.index"
    if _git_tree(repo, folder, index, "add", "-A").returncode != 0:
        raise RuntimeError("git add во временный индекс не удался")
    names = _git_tree(repo, folder, index, "diff", "--cached", "--name-only", ref).stdout.split("\n")
    patches = {}
    for name in [n for n in names if n]:
        patches[name] = _git_tree(repo, folder, index, "diff", "--cached", "--binary", ref, "--", name).stdout
    return patches


def drop_export(ctx: Ctx, folder: Path) -> None:
    """Удаляет выгрузку и её индекс."""
    safe_rmtree(ctx, folder)
    (ctx.tmp / f"{folder.name}.index").unlink(missing_ok=True)


def free_branch(repo: Path, branch: str) -> str:
    """Имя ветки, которой ещё нет ни локально, ни в origin (повторный запуск в тот же день — суффикс -2, -3…)."""
    cand, n = branch, 1
    while git(repo, "rev-parse", "-q", "--verify", f"refs/heads/{cand}") or \
            git(repo, "ls-remote", "--heads", "origin", cand):
        n += 1
        cand = f"{branch}-{n}"
    return cand


def publish_branch(ctx: Ctx, repo: Path, ref: str, branch: str, patches: List[str], message: str,
                   stamp_pages: Optional[List[str]] = None) -> str:
    """Новая ветка от ref во временной рабочей копии: патчи, отметки сверки, коммит, push. Возвращает имя ветки.

    Рабочая копия удаляется обычным `git worktree remove` (без --force: после коммита она чистая),
    локальная ветка — удаляется (она уже в origin).
    """
    branch = free_branch(repo, branch)
    wt = ctx.tmp / ("pub-" + branch.replace("/", "-"))
    if not git_ok(repo, "worktree", "add", "-q", "-b", branch, str(wt), ref):
        raise RuntimeError(f"worktree add {branch} не удался")
    try:
        for patch in patches:
            res = run(["git", "-C", str(wt), "apply", "--index", "--whitespace=nowarn"], input_text=patch)
            if res.returncode != 0:
                raise RuntimeError(f"патч не лёг: {res.stderr.strip()[:300]}")
        if stamp_pages:
            res = run([ctx.cfg["python_bin"], "-I", ctx.cfg["drift"], "stamp", "--repo", str(wt), "--ref", ref,
                       *stamp_pages])
            if res.returncode != 0:
                raise RuntimeError(f"drift stamp: {res.stdout.strip()[:300]}")
            git(wt, "add", "--", *stamp_pages)
        if not git_ok(wt, "commit", "-q", "-m", message):
            raise RuntimeError("коммит не удался (нечего коммитить?)")
        res = run(["git", "-C", str(wt), "push", "-q", "-u", "origin", branch], timeout=180)
        if res.returncode != 0:
            raise RuntimeError(f"push: {res.stderr.strip()[:300]}")
    finally:
        if not git_ok(repo, "worktree", "remove", str(wt)):
            # копия наша и лежит в ctx.tmp (проверяет safe_rmtree) — при сбое посреди шага в ней остались правки
            safe_rmtree(ctx, wt)
        git(repo, "worktree", "prune")
        git(repo, "branch", "-D", branch)
    return branch
