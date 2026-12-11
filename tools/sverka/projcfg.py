"""Настройка проекта — .sverka.json в корне репозитория, читается из origin/<основная ветка>."""
from __future__ import annotations

import fnmatch
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from common import git

CONFIG_FILE = ".sverka.json"
PROJECT_DEFAULTS: Dict[str, Any] = {
    "enabled": True,
    "mode": "dry",
    "people": False,
    "cleanup": True,
    "internal": [],
    "internal_limit": 15,
    "people_groups": [],
    "code_map": [],
    "code_ignore": [".github/**", "scripts/**", "test/**", "tests/**", "**/__tests__/**", "*.test.*"],
    "test_globs": [],
    "text_rules": [],
}


def origin_ref(repo: Path) -> str:
    """origin/<основная ветка>: origin/HEAD, иначе origin/main, origin/master; нет origin — пустая строка."""
    head = git(repo, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD")
    for cand in (head, "origin/main", "origin/master"):
        if cand and git(repo, "rev-parse", "-q", "--verify", cand):
            return cand
    return ""


def load_project(repo: Path, ref: str) -> Optional[Dict[str, Any]]:
    """Читает .sverka.json из ref (не из рабочей папки: она может стоять на старом коммите).

    Нет файла — None (проект идёт только бесплатной частью). Битый JSON — ValueError с понятным текстом.
    """
    raw = git(repo, "show", f"{ref}:{CONFIG_FILE}")
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{CONFIG_FILE} не читается: {exc}") from exc
    cfg = dict(PROJECT_DEFAULTS)
    cfg.update(data)
    for group in cfg["people_groups"]:
        group.setdefault("exclude", [])
        group.setdefault("rank", 9)
    return cfg


def match(path: str, globs: List[str]) -> bool:
    """Путь подходит под любой шаблон (fnmatch: «*» захватывает и «/», «**» работает так же)."""
    return any(fnmatch.fnmatchcase(path, g) for g in globs)


def group_of(path: str, cfg: Dict[str, Any]) -> Optional[str]:
    """id первой группы текстов для людей, под которую попадает путь; группы с людьми важнее internal."""
    for group in cfg["people_groups"]:
        if match(path, group["files"]) and not match(path, group["exclude"]):
            return str(group["id"])
    return None


def is_internal(path: str, cfg: Dict[str, Any]) -> bool:
    """Внутренний документ: подходит под internal и не входит ни в одну группу для людей."""
    return match(path, cfg["internal"]) and group_of(path, cfg) is None


def rank_of(group_id: str, cfg: Dict[str, Any]) -> int:
    """Очерёдность группы для отбора карточек (1 — юридическое и сайт первыми)."""
    for group in cfg["people_groups"]:
        if group["id"] == group_id:
            return int(group["rank"])
    return 9
