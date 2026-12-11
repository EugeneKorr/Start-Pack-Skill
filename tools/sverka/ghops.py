"""GitHub через gh (полный путь: у launchd ~/.local/bin не в PATH): PR, проверки CI, слияние."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from common import Ctx, git, run

BAD = {"FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "ERROR"}
ATTRIBUTION = "\n\n🤖 Generated with [Claude Code](https://claude.com/claude-code)"


def gh(ctx: Ctx, repo: Path, *args: str, timeout: int = 120):
    return run([ctx.cfg["gh_bin"], *args], cwd=repo, timeout=timeout)


def auth_ok(ctx: Ctx) -> bool:
    return run([ctx.cfg["gh_bin"], "auth", "status"], timeout=60).returncode == 0


def has_ci(repo: Path, ref: str) -> bool:
    """В ref есть workflow GitHub Actions, срабатывающий на pull_request."""
    names = [n for n in git(repo, "ls-tree", "--name-only", f"{ref}:.github/workflows").split("\n") if n]
    return any("pull_request" in git(repo, "show", f"{ref}:.github/workflows/{n}") for n in names)


def create_pr(ctx: Ctx, repo: Path, base: str, branch: str, title: str, body: str, draft: bool) -> Dict[str, Any]:
    """gh pr create; возвращает {"number", "url"} или {"error"}."""
    args = ["pr", "create", "--base", base, "--head", branch, "--title", title, "--body", body + ATTRIBUTION]
    if draft:
        args.append("--draft")
    res = gh(ctx, repo, *args)
    url = res.stdout.strip().split("\n")[-1] if res.returncode == 0 else ""
    if not url.rsplit("/", 1)[-1].isdigit():
        return {"error": (res.stderr or res.stdout).strip()[:300] or "gh pr create без адреса"}
    return {"number": int(url.rsplit("/", 1)[-1]), "url": url}


def checks_state(rollup: List[Dict[str, Any]]) -> str:
    """none | pending | failed | ok по statusCheckRollup (CheckRun: status/conclusion, StatusContext: state)."""
    if not rollup:
        return "none"
    pending = failed = False
    for c in rollup:
        status = c.get("status")
        verdict = c.get("conclusion") or c.get("state") or ""
        if verdict in BAD:
            failed = True
        elif (status and status != "COMPLETED") or verdict in ("PENDING", "EXPECTED"):
            pending = True
    return "failed" if failed else "pending" if pending else "ok"


def view(ctx: Ctx, repo: Path, number: int) -> Optional[Dict[str, Any]]:
    res = gh(ctx, repo, "pr", "view", str(number), "--json", "state,mergeable,statusCheckRollup,isDraft")
    return json.loads(res.stdout) if res.returncode == 0 and res.stdout.strip().startswith("{") else None


def close(ctx: Ctx, repo: Path, number: int, comment: str) -> bool:
    return gh(ctx, repo, "pr", "close", str(number), "--delete-branch", "--comment", comment).returncode == 0


def wait_and_merge(ctx: Ctx, repo: Path, number: int, ci: bool, sleep_s: int = 30) -> str:
    """Ждёт проверки и вливает squash: merged | ci_failed | conflict | timeout | error: ….

    Проект без CI (решение Евгения 11.12.2026) — вливается сразу после собственных проверок дирижёра.
    Проект с CI, но проверки к PR так и не пришли за no_checks_grace_min (фильтр путей) — как без CI.
    """
    start = time.time()
    deadline = start + int(ctx.cfg["ci_wait_min"]) * 60
    grace = start + int(ctx.cfg["no_checks_grace_min"]) * 60
    seen = -1   # сколько проверок было на прошлом круге, когда все они уже были зелёными
    while True:
        info = view(ctx, repo, number)
        if info is None:
            return "error: gh pr view не ответил"
        if info["state"] != "OPEN":
            return "merged" if info["state"] == "MERGED" else f"error: PR {info['state']}"
        if info["mergeable"] == "CONFLICTING":
            return "conflict"
        state = checks_state(info.get("statusCheckRollup") or [])
        if state == "failed":
            return "ci_failed"
        ready = info["mergeable"] == "MERGEABLE" and (
            state == "ok" or (state == "none" and (not ci or time.time() > grace)))
        if ready and ci and state == "ok" and seen != len(info["statusCheckRollup"]):
            # зависимые задания CI (needs) появляются в списке через 1–2 с после первого: вливаем, только если
            # список зелёных проверок не изменился за целый круг ожидания
            seen = len(info["statusCheckRollup"])
            ready = False
        if ready:
            res = gh(ctx, repo, "pr", "merge", str(number), "--squash", "--delete-branch", timeout=180)
            if res.returncode == 0:
                return "merged"
            again = view(ctx, repo, number)
            if again and again["state"] == "MERGED":
                return "merged"  # «'main' is already used by worktree» — слито, ветку удалим ниже
            return "error: " + (res.stderr or res.stdout).strip()[:300]
        if time.time() > deadline:
            return "timeout"
        time.sleep(sleep_s)


def delete_remote_branch(repo: Path, branch: str) -> None:
    """Грабля проекта: gh pr merge --delete-branch иногда не удаляет удалённую ветку — добиваем руками."""
    if git(repo, "ls-remote", "--heads", "origin", branch):
        git(repo, "push", "-q", "origin", "--delete", branch)
