"""Опись: основные репозитории в scratch и что в них изменилось с прошлой сверки (всё из origin)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from common import git, git_ok, now_utc
from projcfg import origin_ref


@dataclass
class Survey:
    """Что изменилось в проекте: коммиты (sha, subject, files) и файлы между base и head."""

    name: str
    repo: Path
    ref: str
    head: str
    base: str                      # прошлый head или «7 дней назад» (sha первого родителя диапазона)
    commits: List[Dict[str, Any]] = field(default_factory=list)
    changed: List[str] = field(default_factory=list)


def main_repos(scratch: Path) -> List[Path]:
    """Основные папки репозиториев (.git — папка, не файл рабочей копии) с удалённым origin."""
    if not scratch.is_dir():
        return []
    return sorted(p for p in scratch.iterdir()
                  if (p / ".git").is_dir() and "origin" in git(p, "remote").split("\n"))


def fetch(repo: Path) -> bool:
    """git fetch -q origin с таймаутом; сбой — False (счёт пойдёт по локальной копии origin)."""
    return git_ok(repo, "fetch", "-q", "--prune", "origin", timeout=120)


def parse_log(raw: str) -> List[Dict[str, Any]]:
    """Разбирает git log --format=%x1e%H%x1f%s --name-only в список коммитов."""
    commits = []
    for block in raw.split("\x1e")[1:]:
        lines = [x for x in block.split("\n") if x.strip()]
        if not lines:
            continue
        sha, _, subject = lines[0].partition("\x1f")
        commits.append({"sha": sha, "subject": subject, "files": lines[1:]})
    return commits


def survey(repo: Path, last_head: Optional[str], first_days: int) -> Optional[Survey]:
    """Коммиты origin после last_head (если он ещё в истории), иначе за first_days дней; нет origin — None."""
    ref = origin_ref(repo)
    if not ref:
        return None
    head = git(repo, "rev-parse", ref)
    if last_head and git_ok(repo, "merge-base", "--is-ancestor", last_head, ref):
        rng = [f"{last_head}..{ref}"]
        base = last_head
    else:
        since = (now_utc() - timedelta(days=first_days)).isoformat(timespec="seconds")
        rng = [f"--since={since}", ref]
        oldest = git(repo, "rev-list", "--reverse", f"--since={since}", ref).split("\n")[0]
        base = git(repo, "rev-parse", f"{oldest}^") if oldest else head
        base = base or oldest or head
    raw = git(repo, "log", "--no-merges", "--format=%x1e%H%x1f%s", "--name-only", *rng)
    commits = parse_log(raw)
    changed = sorted({f for c in commits for f in c["files"]})
    return Survey(name=repo.name, repo=repo, ref=ref, head=head, base=base, commits=commits, changed=changed)
