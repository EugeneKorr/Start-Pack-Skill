"""Общее для тестов: временные репозитории с «origin» (голый репозиторий рядом) и настройки сверки."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Dict, Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from common import Ctx, load_ctx  # noqa: E402

FAKES = HERE / "fakes"
GIT_ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")


def sh(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True,
                          env=GIT_ENV).stdout.strip()


def make_repo(root: Path, name: str, files: Dict[str, str]) -> Path:
    """root/<name> — основная папка, root/origins/<name>.git — её origin; один коммит с files, push в main."""
    bare = root / "origins" / f"{name}.git"
    bare.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    repo = root / name
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    sh(repo, "config", "user.email", "t@t")
    sh(repo, "config", "user.name", "t")
    sh(repo, "remote", "add", "origin", str(bare))
    commit(repo, files, "init")
    sh(repo, "push", "-q", "-u", "origin", "main")
    sh(repo, "remote", "set-head", "origin", "main")
    return repo


def commit(repo: Path, files: Dict[str, str], msg: str, push: bool = False) -> str:
    for path, text in files.items():
        p = repo / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    sh(repo, "add", "-A")
    sh(repo, "commit", "-q", "-m", msg)
    if push:
        sh(repo, "push", "-q", "origin", "HEAD:main")
        sh(repo, "fetch", "-q", "origin")
    return sh(repo, "rev-parse", "HEAD")


def make_ctx(base: Path, scratch: Path, extra: Optional[dict] = None) -> Ctx:
    """Папка сверки base с config.json на поддельные gh/claude/limits; drift выключен (нет файла)."""
    base.mkdir(parents=True, exist_ok=True)
    cfg = {"scratch": str(scratch), "gh_bin": str(FAKES / "gh"), "claude_bin": str(FAKES / "claude"),
           "limits": str(FAKES / "limits.sh"), "drift": str(base / "no-drift.py"), "net_host": "localhost",
           "net_wait_s": 0, "ci_wait_min": 1, "no_checks_grace_min": 0, "clean_mac": str(base / "no-clean-mac"),
           "tmp": str(base / "tmp")}   # не ~/Library/Caches/sverka: тесты не трогают папку боевых выгрузок
    cfg.update(extra or {})
    (base / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    return load_ctx(base)


PARCELO_CFG = {
    "enabled": True, "mode": "live", "people": True, "cleanup": True,
    "internal": ["wiki/*.md", "docs/implemented.md"],
    "people_groups": [
        {"id": "legal", "files": ["web/app/legal/**"], "rank": 1},
        {"id": "site", "files": ["web/app/**/page.tsx"], "exclude": ["web/app/admin/**"], "rank": 1},
        {"id": "answers", "files": ["docs/client-answers/*.md"], "rank": 3},
        {"id": "staff", "files": ["docs/staff/*.md"], "rank": 4},
    ],
    "code_map": [
        {"code": ["src/services/pricing/**"], "docs": ["answers", "wiki/*.md"]},
        {"code": ["web/app/admin/**"], "docs": ["staff"]},
    ],
    "test_globs": ["test/*Text.test.mjs"],
    "text_rules": ["parcelo-bez-perevozchika"],
}
