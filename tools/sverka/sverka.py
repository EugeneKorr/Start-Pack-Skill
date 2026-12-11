#!/usr/bin/env python3
"""Еженедельная сверка документации с кодом и уборка рабочих копий — дирижёр.

Запуск (launchd com.evgenij.sverka, пн 03:17; руками — так же):
    /usr/bin/python3 -I ~/.claude/tools/sverka/sverka.py run [--dry] [--only ИМЯ ...] [--no-model] [--no-cleanup]
    /usr/bin/python3 -I ~/.claude/tools/sverka/sverka.py status

Рубильники: файл OFF рядом (выход сразу); config.json "mode": "dry" (только отчёт везде, так по умолчанию);
в проекте — .sverka.json: enabled / mode / people / cleanup. Спек: chat-memory docs/specs/2026-12-11-ezhenedelnaya-sverka.md.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import sys
import os
import signal
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cards as cardlib  # noqa: E402
import cleanup  # noqa: E402
import ghops  # noqa: E402
import mechanics  # noqa: E402
import model  # noqa: E402
import report  # noqa: E402
import validate  # noqa: E402
import workspace  # noqa: E402
from common import BASE, Ctx, git, load_ctx, local_date, now_iso, read_state, run, state_lock  # noqa: E402
from inventory import Survey, fetch, main_repos, survey  # noqa: E402
from projcfg import load_project, rank_of  # noqa: E402

MODEL_NAMES = {"sonnet": "Claude Sonnet 5.5", "opus": "Claude Opus 5.5", "haiku": "Claude Haiku 5.5", "fable": "Claude Fable 5.2"}
CO_AUTHOR = "\n\nCo-Authored-By: {} <noreply@anthropic.com>".format(
    MODEL_NAMES.get(load_ctx().cfg["model"], "Claude Sonnet 5.5"))


def wait_net(ctx: Ctx) -> bool:
    """Ждёт DNS (после пробуждения Мака сеть оживает не сразу), как ops/wait_net.sh chat-memory."""
    waited = 0
    while waited <= int(ctx.cfg["net_wait_s"]):
        res = run(["/usr/bin/dscacheutil", "-q", "host", "-a", "name", ctx.cfg["net_host"]], timeout=30)
        if "ip_address" in res.stdout:
            return True
        time.sleep(10)
        waited += 10
    return False


def window_percent(ctx: Ctx) -> Optional[float]:
    """% пятичасового окна с сервера (limits.sh); ключ входа истёк или сбой — None."""
    res = run(["/bin/bash", ctx.cfg["limits"]], timeout=30)
    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError:
        return None
    for lim in data.get("limits") or []:
        if lim.get("kind") == "session":
            return float(lim.get("percent_precise", lim.get("percent", 0)))
    return None


def model_allowed(ctx: Ctx, night: Dict[str, Any]) -> bool:
    """Модель можно запускать: окно израсходовано не больше window_limit % (неизвестно — можно, ночью оно свежее)."""
    pct = window_percent(ctx)
    if pct is None:
        night["preflight"].append("проценты окна не получены (ключ входа истёк?) — модель идёт, ночью окно свежее")
        return True
    if pct > float(ctx.cfg["window_limit"]):
        night["preflight"].append(f"окно израсходовано на {pct:.0f} % > {ctx.cfg['window_limit']} % — модель пропущена")
        return False
    night["preflight"].append(f"окно: {pct:.0f} %")
    return True


def clean_own_tmp(ctx: Ctx, repos: List[Path]) -> None:
    """Остатки прошлого упавшего запуска: рабочие копии сверки в ctx.tmp и выгрузки."""
    tmp = ctx.tmp.resolve() if ctx.tmp.exists() else None
    if tmp:
        for repo in repos:
            for line in git(repo, "worktree", "list", "--porcelain").split("\n"):
                if line.startswith("worktree ") and tmp in Path(line[9:]).resolve().parents:
                    git(repo, "worktree", "remove", "--force", line[9:])
            git(repo, "worktree", "prune")
        for child in ctx.tmp.iterdir():
            if child.is_dir():
                workspace.safe_rmtree(ctx, child)
            else:
                child.unlink()
    ctx.tmp.mkdir(parents=True, exist_ok=True)


def rejected_examples(state: Dict[str, Any], project: str) -> List[Dict[str, str]]:
    return [c for c in state["cards"].values() if c["project"] == project and c["status"] == "rejected"]


def model_stage(ctx: Ctx, sv: Survey, cfg: Dict[str, Any], dry: bool, state: Dict[str, Any],
                row: Dict[str, Any], night: Dict[str, Any], pending: List[Dict[str, Any]]) -> bool:
    """Модель по одному проекту; True — проект обработан без ошибок (можно сдвинуть точку отсчёта)."""
    drift = mechanics.drift_report(ctx, sv.repo, sv.head)
    if drift:
        lag = sum(r["status"] == "lag" for r in drift["pages"])
        broken = sum(r["status"] == "broken" for r in drift["pages"])
        row["drift"] = f"страниц с якорями {len(drift['pages'])}, отстали {lag}, битых {broken}"
    tg = mechanics.targets(sv, cfg, drift)
    row["unmapped"] = tg["unmapped"]
    revisit = state["revisit"].get(sv.name, [])
    if cfg["people"]:   # возврат к карточке: её группа могла быть не задета кодом на этой неделе — файл всё равно разрешён
        known = {g["id"] for g in cfg["people_groups"]}
        for item in revisit:
            if item.get("group") in known:
                entry = tg["people"].setdefault(item["group"], {"files": [], "why": ["возврат к прошлой карточке"]})
                if item["file"] not in entry["files"]:
                    entry["files"].append(item["file"])
    if cfg["people"]:   # возврат к карточке: её группа могла быть не задета кодом на этой неделе — файл всё равно разрешён
        known = {g["id"] for g in cfg["people_groups"]}
        for item in revisit:
            if item.get("group") in known:
                entry = tg["people"].setdefault(item["group"], {"files": [], "why": ["возврат к прошлой карточке"]})
                if item["file"] not in entry["files"]:
                    entry["files"].append(item["file"])
    if not tg["internal"] and not tg["people"] and not revisit:
        row["lines"].append("сверять нечего: документы, задетые кодом, не найдены")
        return True
    if not night["model_ok"]:
        row["lines"].append("модель пропущена (предполётная проверка)")
        return False
    folder = workspace.export_tree(ctx, sv.repo, sv.head, f"m-{sv.name}")
    try:
        digest = mechanics.write_materials(ctx, sv, tg, drift, folder)
        prompt = model.build_prompt(sv.name, sv.ref, digest, cfg["text_rules"], cfg["test_globs"],
                                    rejected_examples(state, sv.name), revisit,
                                    [c for c in state["cards"].values()
                                     if c["project"] == sv.name and c["status"] in cardlib.OPEN])
        log = ctx.reports / night["date"] / f"{sv.name}.jsonl"
        res = model.run_model(ctx, folder, prompt, log)
        row["model"] = {k: res[k] for k in ("ok", "error", "turns", "cost_usd", "denials")}
        night["totals"]["cost_usd"] += res["cost_usd"]
        if not res["ok"]:
            night["errors"].append(f"{sv.name}: модель — {res['error']}")
            return False
        answer = model.parse_answer(res["text"])
        patches = workspace.collect_patches(ctx, sv.repo, sv.head, folder)
        val = validate.validate(answer, patches, cfg, tg, sv.repo, sv.head, folder, state["rejected"])
    finally:
        workspace.drop_export(ctx, folder)
    row["notes"] = val["notes"]
    row["dropped"] = val["dropped"]
    if val["fatal"]:
        night["errors"] += [f"{sv.name}: публикация запрещена — {x}" for x in val["fatal"]]
        return False
    drift_pages = {r["page"] for r in (drift or {}).get("pages", [])}
    stamp = sorted(set(val["checked"]) & drift_pages)
    if dry:
        row["lines"].append(f"поправила бы внутренние: {', '.join(val['internal']) or 'нет'}; "
                            f"отметила бы проверенными: {', '.join(stamp) or 'нет'}")
        if val["internal"]:
            diff = ctx.reports / night["date"] / f"{sv.name}-internal.diff"
            diff.write_text("\n".join(val["patches"][f] for f in val["internal"]), encoding="utf-8")
            row["lines"].append(f"дифф внутренних правок (для оценки ложных тревог): {diff}")
        row["cards"] = [dict(c, status="dry: карточка не создана") for c in val["cards"]]
        return True  # в dry очередь revisit не расходуется
    if val["internal"] or stamp:
        publish_internal(ctx, sv, val, stamp, row, night)
    for card in val["cards"]:
        pending.append(dict(card, project=sv.name, repo=str(sv.repo), ref=sv.ref, head=sv.head))
    night["consumed"][sv.name] = list(revisit)
    return True


def publish_internal(ctx: Ctx, sv: Survey, val: Dict[str, Any], stamp: List[str], row: Dict[str, Any],
                     night: Dict[str, Any]) -> None:
    """Один PR внутренних правок и отметок wiki-drift; влить после проверок, иначе закрыть."""
    base = sv.ref.split("/", 1)[1]
    branch = f"sverka/{sv.name}-{night['date']}"
    patches = [val["patches"][f] for f in val["internal"]]
    try:
        branch = workspace.publish_branch(ctx, sv.repo, sv.head, branch, patches,
                                          f"docs(sverka): {sv.name} {night['date']}{CO_AUTHOR}", stamp)
    except RuntimeError as exc:
        night["errors"].append(f"{sv.name}: ветка внутренних правок — {exc}")
        return
    body = ("Еженедельная сверка документации с кодом (`~/.claude/tools/sverka`).\n\n"
            f"Правки: {', '.join(val['internal']) or 'нет'}\n\nОтмечены проверенными (wiki-drift): {', '.join(stamp) or 'нет'}")
    pr = ghops.create_pr(ctx, sv.repo, base, branch, f"docs(sverka): {sv.name} {night['date']}", body, draft=False)
    if "error" in pr:
        night["errors"].append(f"{sv.name}: PR не создан — {pr['error']}")
        return
    verdict = ghops.wait_and_merge(ctx, sv.repo, pr["number"], ghops.has_ci(sv.repo, sv.ref))
    if verdict == "merged":
        night["totals"]["merged"] += 1
        ghops.delete_remote_branch(sv.repo, branch)
        row["lines"].append(f"влит PR {pr['url']}")
    else:
        ghops.close(ctx, sv.repo, pr["number"], f"Сверка: не влит ({verdict}), закрыт автоматически.")
        night["errors"].append(f"{sv.name}: PR {pr['url']} не влит — {verdict}, закрыт")


def cards_stage(ctx: Ctx, pending: List[Dict[str, Any]], state: Dict[str, Any], night: Dict[str, Any],
                rows: Dict[str, Dict[str, Any]]) -> None:
    """Отбор карточек (не больше max_cards открытых на все проекты) и черновики PR.

    Сверяется со свежим state.json: пока шла ночь, Евгений мог ответить на странице. Каждая новая карточка
    записывается в state.json сразу после создания PR — сбой ночи дальше не оставит черновик PR без карточки.
    """
    fresh = read_state(ctx)
    taken = {(c["project"], c["file"]) for c in fresh["cards"].values() if c["status"] in cardlib.OPEN}
    todo: List[Dict[str, Any]] = []
    for card in pending:
        key = (card["project"], card["file"])
        if key in taken:
            why = "по файлу уже есть карточка без ответа — новая не создаётся"
        elif card["fp"] in fresh["rejected"]:
            why = "Евгений уже отклонил эту правку"
        else:
            taken.add(key)
            todo.append(card)
            continue
        rows[card["project"]].setdefault("dropped", []).append({"card": card, "reason": why})
    cfgs = {p["project"]: load_project(Path(p["repo"]), p["ref"]) for p in todo}
    chosen, waiting = cardlib.select(todo, lambda c: rank_of(c["group"], cfgs[c["project"]] or {"people_groups": []}),
                                     int(ctx.cfg["max_cards"]) - cardlib.open_count(fresh))
    for card in waiting:
        night["revisit_add"].append((card["project"], cardlib.revisit_entry(card, "ждала очереди")))
        rows[card["project"]].setdefault("cards", []).append(dict(card, status="ждёт следующей недели"))
        night["totals"]["waiting"] += 1
    for card in chosen:
        repo = Path(card["repo"])
        branch = f"sverka/{card['project']}-{card['group']}-{card['fp'][:8]}"
        try:
            branch = workspace.publish_branch(ctx, repo, card["head"], branch, card["patches"],
                                              f"docs(sverka): {card['group']} — {card['file']}{CO_AUTHOR}")
        except RuntimeError as exc:
            night["errors"].append(f"{card['project']}: карточка {card['file']} — {exc}")
            night["revisit_add"].append((card["project"], cardlib.revisit_entry(card, "не опубликована: сбой ветки")))
            continue
        body = (f"Карточка сверки — влить по «да» Евгения на странице http://127.0.0.1:{ctx.cfg['port']}/\n\n"
                f"**Было:** {card['before']}\n\n**Стало:** {card['after']}\n\n"
                f"**Причина:** {card.get('commit', '')} — {card.get('why', '')}\n\n"
                f"**Тест:** {card.get('test_file') or 'нет'} — {card.get('test_note', '')}")
        pr = ghops.create_pr(ctx, repo, card["ref"].split("/", 1)[1], branch,
                             f"docs(sverka): {card['group']} — {card['file']}", body, draft=True)
        if "error" in pr:
            night["errors"].append(f"{card['project']}: черновик PR {card['file']} — {pr['error']}")
            ghops.delete_remote_branch(repo, branch)
            night["revisit_add"].append((card["project"], cardlib.revisit_entry(card, "не опубликована: сбой PR")))
            continue
        cid = f"{card['project']}-{card['fp']}-{pr['number']}"   # номер PR в id: возврат той же правки — новая карточка
        saved = {k: card.get(k) for k in ("project", "repo", "group", "file", "before", "after", "commit", "why",
                                          "test_file", "test_note", "fp", "diff")}
        saved.update(id=cid, pr=pr["number"], url=pr["url"], branch=branch, status="open", created=now_iso(),
                     ci=ghops.has_ci(repo, card["ref"]))
        with state_lock(ctx) as live:
            live["cards"][cid] = saved
        state["cards"][cid] = saved
        rows[card["project"]].setdefault("cards", []).append(dict(saved, status="черновик PR"))
        night["totals"]["cards"] += 1


def expire_cards(ctx: Ctx, state: Dict[str, Any], night: Dict[str, Any]) -> None:
    """Карточки без ответа дольше card_ttl_days: черновик PR закрыть, правку — в очередь следующей ночи."""
    for cid in cardlib.expired(state, int(ctx.cfg["card_ttl_days"])):
        card = state["cards"][cid]
        ghops.close(ctx, Path(card["repo"]), card["pr"], "Сверка: без ответа 14 дней — закрыт, правка вернётся в очередь.")
        card["status"] = "expired"
        night["revisit_add"].append((card["project"], cardlib.revisit_entry(card, "истёк срок")))
        night["preflight"].append(f"карточка {card['file']} ({card['project']}) истекла — PR #{card['pr']} закрыт")


def cleanup_stage(ctx: Ctx, repos: List[Path], allowed: Dict[str, bool], project_dry: Dict[str, bool], dry: bool,
                  night: Dict[str, Any]) -> None:
    """Уборка по критерию /clean-mac. "cleanup": false — проект пропускается; "mode": "dry" проекта — только список."""
    audit = cleanup.load_audit(ctx)
    busy = cleanup.busy_dirs()
    if not busy:   # у самого дирижёра есть рабочая папка — пустой ответ значит, что lsof не сработал
        raise RuntimeError("lsof не вернул рабочие папки процессов — открытые сессии не видны, уборка пропущена")
    todo = cleanup.plan([r for r in repos if allowed.get(r.name, False)], audit.worktrees_of, busy)
    quiet = int(ctx.cfg["cleanup_quiet_hours"]) * 60
    for w in list(todo["remove"]):   # решение Евгения 11.12.2026: сессия могла работать в копии по полному пути
        if audit.recently_touched(Path(w["path"]), quiet):
            todo["remove"].remove(w)
            todo["keep"].append(dict(w, verdict="keep", reasons=[f"правки моложе {ctx.cfg['cleanup_quiet_hours']} ч"]))
    listed = [w for w in todo["remove"] if dry or project_dry.get(Path(w["repo"]).name, False)]
    done = cleanup.remove([w for w in todo["remove"] if w not in listed])
    night["cleanup"] = {"removed": done, "candidates": listed, "keep": todo["keep"]}
    night["totals"]["removed"] = sum(1 for w in done if w.get("removed"))


def global_dry_forced(night: Dict[str, Any]) -> bool:
    """dry не по настройке, а вынужденный (gh не авторизован) — неделя не засчитывается."""
    return night["mode"] == "dry (gh)"


def week_id() -> str:
    """Неделя ISO по часам Мака: «2026-W51»."""
    y, w, _ = datetime.now().isocalendar()
    return f"{y}-W{w:02d}"


def run_night(ctx: Ctx, args: argparse.Namespace) -> Dict[str, Any]:
    global_dry = bool(args.dry) or ctx.cfg["mode"] != "live"
    night: Dict[str, Any] = {"date": local_date(), "mode": "dry" if global_dry else "live", "projects": [],
                             "errors": [], "preflight": [], "cleanup": {}, "model_ok": False,
                             "consumed": {}, "revisit_add": [],
                             "totals": {"merged": 0, "cards": 0, "waiting": 0, "removed": 0, "errors": 0, "cost_usd": 0.0}}
    repos = main_repos(Path(ctx.cfg["scratch"]).expanduser())
    if args.only:
        repos = [r for r in repos if r.name in args.only]
    clean_own_tmp(ctx, repos)
    if not wait_net(ctx):
        night["preflight"].append(f"сети нет ({ctx.cfg['net_host']} не разрешился) — работаю по локальным копиям origin")
    gh_ok = ghops.auth_ok(ctx)
    if not gh_ok:
        night["preflight"].append("gh не авторизован — публикации нет, только отчёт")
        global_dry = True
        night["mode"] = "dry (gh)"
    night["model_ok"] = (not args.no_model) and model_allowed(ctx, night)
    state = read_state(ctx)
    night["week"] = week_id()
    if not global_dry:
        expire_cards(ctx, state, night)
    rows: Dict[str, Dict[str, Any]] = {}
    cleanup_allowed: Dict[str, bool] = {}
    cleanup_dry: Dict[str, bool] = {}
    pending: List[Dict[str, Any]] = []
    for repo in repos:
        if not fetch(repo):
            night["preflight"].append(f"{repo.name}: git fetch не удался — счёт по локальной копии origin (могла устареть)")
        row: Dict[str, Any] = {"name": repo.name, "commits": 0, "lines": []}
        cleanup_allowed[repo.name] = False   # битый .sverka.json или сбой описи — рабочие копии проекта не трогаем
        try:
            sv = survey(repo, state["projects"].get(repo.name, {}).get("last_head"), int(ctx.cfg["first_days"]))
            if sv is None:
                continue
            cfg = load_project(repo, sv.ref)
            cleanup_allowed[repo.name] = bool(cfg["cleanup"]) if cfg else True
            cleanup_dry[repo.name] = bool(cfg) and cfg["mode"] != "live"
            row["commits"] = len(sv.commits)
            if not sv.commits and not (cfg and state["revisit"].get(repo.name)):
                continue
            rows[repo.name] = row
            night["projects"].append(row)
            dry = global_dry or not cfg or cfg["mode"] != "live"
            ok = True
            if cfg and cfg["enabled"]:
                ok = model_stage(ctx, sv, cfg, dry, state, row, night, pending)
            else:
                drift = mechanics.drift_report(ctx, repo, sv.ref)
                if drift:
                    lag = sum(r["status"] == "lag" for r in drift["pages"])
                    row["drift"] = f"страниц с якорями {len(drift['pages'])}, отстали {lag} (без модели: нет .sverka.json)"
            if ok and not dry:
                state["projects"].setdefault(repo.name, {})["last_head"] = sv.head
        except Exception as exc:  # noqa: BLE001 — сбой одного проекта не останавливает остальные
            night["errors"].append(f"{repo.name}: {type(exc).__name__}: {exc}")
    if pending and not global_dry:
        try:
            cards_stage(ctx, pending, state, night, rows)
        except Exception as exc:  # noqa: BLE001 — итог ночи (state.json, отчёт) должен записаться в любом случае
            night["errors"].append(f"карточки: {type(exc).__name__}: {exc}")
    if not args.no_cleanup:
        try:
            cleanup_stage(ctx, repos, cleanup_allowed, cleanup_dry, global_dry, night)
        except Exception as exc:  # noqa: BLE001
            night["errors"].append(f"уборка: {type(exc).__name__}: {exc}")
    night["totals"]["errors"] = len(night["errors"])
    # неделя засчитана, если модель могла работать (окно, флаги) и это полный запуск, а не --only
    night["model_done"] = bool(night["model_ok"]) and not args.only and not global_dry_forced(night)
    night["history_keep"] = ctx.cfg["history_keep"]
    with state_lock(ctx) as live:
        merge_state(live, state, night)
    return night


def merge_state(live: Dict[str, Any], night_state: Dict[str, Any], night: Dict[str, Any]) -> None:
    """Сводит итог ночи с состоянием на диске: пока шла ночь, страница могла записать ответы кнопками."""
    for cid, card in night_state["cards"].items():
        cur = live["cards"].get(cid)
        if cur is None or (card["status"] == "expired" and cur["status"] == "open"):
            live["cards"][cid] = card
    for project, used in night["consumed"].items():
        live["revisit"][project] = [e for e in live["revisit"].get(project, []) if e not in used]
    for project, entry in night["revisit_add"]:
        live["revisit"].setdefault(project, []).append(entry)
    live["revisit"] = {k: v for k, v in live["revisit"].items() if v}
    live["projects"] = night_state["projects"]
    live["history"].append({"date": night["date"], "at": now_iso(), "mode": night["mode"], **night["totals"]})
    live["history"] = live["history"][-int(night.get("history_keep", 200)):]
    if night.get("model_done"):
        live["model_week"] = night["week"]
    live["last_run"] = now_iso()


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="sverka.py")
    ap.add_argument("cmd", choices=["run", "status"])
    ap.add_argument("--dry", action="store_true", help="только отчёт, без PR, слияний и удалений")
    ap.add_argument("--only", nargs="*", help="только эти проекты (имена папок)")
    ap.add_argument("--no-model", action="store_true")
    ap.add_argument("--no-cleanup", action="store_true")
    ap.add_argument("--base", default=str(BASE), help="папка состояния (для тестов)")
    ap.add_argument("--scheduled", action="store_true",
                    help="запуск launchd (пн, вт, ср): во вт и ср — только если на этой неделе модель ещё не отработала")
    args = ap.parse_args(argv)
    ctx = load_ctx(Path(args.base))
    if args.cmd == "status":
        state = read_state(ctx)
        last = state["history"][-1] if state["history"] else None
        print(f"последний запуск: {last or 'не было'}; открытых карточек: {cardlib.open_count(state)}")
        return 0
    if ctx.off.exists():
        print("сверка выключена (файл OFF)")
        return 0
    if args.scheduled and datetime.now().weekday() > 0 and read_state(ctx).get("model_week") == week_id():
        print("на этой неделе сверка уже прошла — повтор не нужен")
        return 0
    ctx.base.mkdir(parents=True, exist_ok=True)
    with open(ctx.base / ".run.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("сверка уже идёт — выхожу")
            return 0
        signal.signal(signal.SIGALRM, lambda *_: os._exit(3))   # зависший запуск не блокирует следующие понедельники
        signal.alarm(int(ctx.cfg["night_limit_h"]) * 3600)
        try:
            night = run_night(ctx, args)
            text = report.render(night)
        except Exception as exc:  # noqa: BLE001 — молча упавшая ночь хуже всего: отчёт и напоминание будут всегда
            import traceback
            ctx.reports.mkdir(parents=True, exist_ok=True)
            crash = ctx.reports / f"{local_date()}-sboy.md"
            crash.write_text(f"# Сверка {local_date()} — сбой\n\n```\n{traceback.format_exc()}```\n", encoding="utf-8")
            print(f"сверка упала: {type(exc).__name__}: {exc}; отчёт: {crash}")
            if not args.only:
                report.remind(f"Сверка упала ({type(exc).__name__}) — посмотри отчёт: {crash}")
            return 1
        finally:
            signal.alarm(0)
    ctx.reports.mkdir(parents=True, exist_ok=True)
    path = ctx.reports / f"{night['date']}.md"
    n = 2
    while path.exists():   # второй запуск в тот же день не затирает первый отчёт
        path = ctx.reports / f"{night['date']}-{n}.md"
        n += 1
    path.write_text(text, encoding="utf-8")
    line = report.summary_line(night, int(ctx.cfg["port"]))
    print(line)
    print(f"отчёт: {path}")
    if not args.only:
        t = night["totals"]
        report.remind(line + f" Отчёт: {path}", loud=bool(t["cards"] or t["errors"] or t["removed"] or t["merged"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
