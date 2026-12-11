"""Общее для сверки: настройки, запуск команд, время, состояние state.json под блокировкой.

Только стандартная библиотека Python 3.9 (/usr/bin/python3 -I). Спек: chat-memory
docs/specs/2026-12-11-ezhenedelnaya-sverka.md, план: docs/plans/2026-12-11-ezhenedelnaya-sverka/plan.md.
"""
from __future__ import annotations

import copy
import fcntl
import json
import os
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

HOME = Path.home()
BASE = Path(__file__).resolve().parent

DEFAULTS: Dict[str, Any] = {
    "mode": "dry",                      # dry — только отчёт везде; live — по .sverka.json проектов
    "scratch": str(HOME / "gemini/antigravity/scratch"),
    "max_cards": 10,                    # открытых карточек на все проекты одновременно
    "window_limit": 50,                 # % пятичасового окна, после которого модель не запускается
    "port": 8779,
    "model": "sonnet",
    "timeout_min": 40,
    "first_days": 7,                    # первый запуск по проекту — коммиты за 7 дней
    "card_ttl_days": 14,
    "ci_wait_min": 30,
    "no_checks_grace_min": 5,           # проверки так и не появились — как проект без CI
    "digest_limit": 60000,
    "diff_limit": 200000,               # байт на один файл диффа для модели
    "python_bin": "/usr/bin/python3",
    "claude_bin": str(HOME / ".local/bin/claude"),
    "gh_bin": str(HOME / ".local/bin/gh"),
    "drift": str(HOME / ".claude/tools/wiki-drift/drift.py"),
    "clean_mac": str(HOME / ".claude/tools/clean-mac"),
    "limits": str(HOME / ".claude/tools/usage/limits.sh"),
    "net_host": "github.com",
    "tmp": str(HOME / "Library/Caches/sverka"),   # вне ~/.claude: --restricted может счесть её файлами настроек
    "cleanup_quiet_hours": 48,          # ночная уборка: копии без правок меньше 48 ч не трогать (решение 11.12)
    "night_limit_h": 8,                 # потолок на всю ночь
    "history_keep": 200,
    "net_wait_s": 180,
}

EMPTY_STATE: Dict[str, Any] = {"projects": {}, "cards": {}, "rejected": [], "revisit": {}, "history": []}


@dataclass
class Ctx:
    """Папка сверки и её настройки (config.json поверх DEFAULTS)."""

    base: Path
    cfg: Dict[str, Any]

    @property
    def state_path(self) -> Path:
        return self.base / "state.json"

    @property
    def reports(self) -> Path:
        return self.base / "reports"

    @property
    def tmp(self) -> Path:
        return Path(self.cfg["tmp"]).expanduser() if self.cfg.get("tmp") else self.base / "tmp"

    @property
    def off(self) -> Path:
        return self.base / "OFF"


def load_ctx(base: Path = BASE, overrides: Optional[Dict[str, Any]] = None) -> Ctx:
    """Читает base/config.json поверх DEFAULTS; overrides — для тестов и флагов командной строки."""
    cfg = dict(DEFAULTS)
    path = base / "config.json"
    if path.is_file():
        cfg.update(json.loads(path.read_text(encoding="utf-8")))
    if overrides:
        cfg.update(overrides)
    return Ctx(base=base, cfg=cfg)


def child_env() -> Dict[str, str]:
    """Окружение для git/gh/claude: у launchd PATH пустой, а gh и claude лежат в ~/.local/bin."""
    env = dict(os.environ)
    env["PATH"] = f"{HOME}/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    env.setdefault("LANG", "en_US.UTF-8")
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GH_PROMPT_DISABLED"] = "1"
    return env


def run(cmd: List[str], cwd: Optional[Path] = None, timeout: int = 600,
        input_text: Optional[str] = None, env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
    """Запускает команду; сбой запуска или таймаут — код 124 и текст ошибки в stderr, без исключения."""
    try:
        return subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True,
                              timeout=timeout, input=input_text, env=env or child_env())
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(cmd, 124, "", str(exc))


def git(repo: Path, *args: str, timeout: int = 120) -> str:
    """git -C repo …; stdout без хвостового перевода строки, при ошибке — пустая строка."""
    res = run(["git", "-c", "core.quotePath=false", "-C", str(repo), *args], timeout=timeout)
    return res.stdout.rstrip("\n") if res.returncode == 0 else ""


def git_ok(repo: Path, *args: str, timeout: int = 120) -> bool:
    """git -C repo … завершился с кодом 0."""
    return run(["git", "-c", "core.quotePath=false", "-C", str(repo), *args], timeout=timeout).returncode == 0


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    """Полное время ISO в UTC (не дата: грабля git log --since=<дата>)."""
    return now_utc().isoformat(timespec="seconds")


def parse_iso(text: str) -> datetime:
    return datetime.fromisoformat(text)


def local_date() -> str:
    """Дата по часам Мака (решение §6.1 спека: расписание и имена отчётов — по часам Мака)."""
    return datetime.now().strftime("%Y-%m-%d")


def read_state(ctx: Ctx) -> Dict[str, Any]:
    """state.json или пустое состояние; недостающие ключи дописываются."""
    state = copy.deepcopy(EMPTY_STATE)
    if ctx.state_path.is_file():
        state.update(json.loads(ctx.state_path.read_text(encoding="utf-8")))
    for key, val in EMPTY_STATE.items():
        state.setdefault(key, copy.deepcopy(val))
    return state


@contextmanager
def state_lock(ctx: Ctx) -> Iterator[Dict[str, Any]]:
    """Читает state.json под блокировкой файла и записывает обратно, если блок завершился без исключения.

    Ночной запуск и сервер страницы пишут одно состояние — блокировка не даёт затереть ответ кнопкой.
    """
    ctx.base.mkdir(parents=True, exist_ok=True)
    with open(ctx.base / ".state.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = read_state(ctx)
        yield state
        tmp = ctx.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(ctx.state_path)
