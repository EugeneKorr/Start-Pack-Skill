"""Механика без модели: отчёт wiki-drift, задетые документы по карте code_map, материалы для модели."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from common import Ctx, git, run
from inventory import Survey
from projcfg import group_of, is_internal, match


def drift_report(ctx: Ctx, repo: Path, ref: str) -> Optional[Dict[str, Any]]:
    """drift.py --json по ref; выключено (нет wiki/.drift.json) или сбой — None."""
    res = run([ctx.cfg["python_bin"], "-I", ctx.cfg["drift"], "--repo", str(repo), "--ref", ref, "--json"], timeout=600)
    out = res.stdout.strip()
    if res.returncode != 0 or not out.startswith("{"):
        return None
    return json.loads(out)


CODE_EXT = ("py", "js", "mjs", "cjs", "ts", "tsx", "jsx", "sql", "sh", "toml", "yml", "yaml", "rs", "go")


def is_code(path: str) -> bool:
    """Файл кода: расширение из CODE_EXT и не в docs/, wiki/ (данные, отчёты и тексты карту не задевают)."""
    return path.rsplit(".", 1)[-1] in CODE_EXT and not path.startswith(("docs/", "wiki/"))


def targets(sv: Survey, cfg: Dict[str, Any], drift: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Что сверять в проекте.

    internal: {путь: [причины]} — отставшие страницы wiki-drift (не больше internal_limit) и внутренние
    документы из code_map; people: {id группы: {"files": [...], "why": [файлы кода]}} — только при people;
    unmapped: менявшиеся файлы кода, не попавшие ни в одно правило карты (сигнал дописать карту).
    """
    tree = [f for f in git(sv.repo, "ls-tree", "-r", "--name-only", sv.head).split("\n") if f]
    internal: Dict[str, List[str]] = {}
    people: Dict[str, Dict[str, List[str]]] = {}
    if drift:
        # только страницы, которые .sverka.json считает внутренними (иначе правка упрётся в validate → fatal);
        # сначала реально отставшие, «битая ссылка без изменений кода» — в конец, иначе она занимает место каждую неделю
        lagging = [r for r in drift["pages"] if r["status"] in ("lag", "broken") and is_internal(r["page"], cfg)]
        lagging.sort(key=lambda r: (r["lag"] == 0, -r["lag"], r["page"]))
        for row in lagging[: int(cfg["internal_limit"])]:
            why = f"wiki-drift: {row['status']}, отстала на {row['lag']} коммит(ов) с {row['cursor']}"
            if row["broken"]:
                why += f"; битые ссылки: {', '.join(row['broken'])}"
            internal.setdefault(row["page"], []).append(why)
    mapped = set()
    for rule in cfg["code_map"]:
        hit = [f for f in sv.changed if match(f, rule["code"])]
        if not hit:
            continue
        mapped.update(hit)
        for doc in rule["docs"]:
            if any(g["id"] == doc for g in cfg["people_groups"]):
                if cfg["people"]:
                    entry = people.setdefault(doc, {"files": [], "why": []})
                    entry["why"] = sorted(set(entry["why"]) | set(hit))
            else:
                for path in tree:
                    if match(path, [doc]) and is_internal(path, cfg):
                        internal.setdefault(path, []).append("code_map: " + ", ".join(hit[:5]))
    for gid, entry in people.items():
        entry["files"] = [p for p in tree if group_of(p, cfg) == gid]
    # карта пуста (проект сверяется только по wiki-drift) — «не по карте» был бы весь код, это шум
    unmapped = [f for f in sv.changed if is_code(f) and f not in mapped and not match(f, cfg.get("code_ignore", []))
                ] if cfg["code_map"] else []
    return {"internal": internal, "people": people, "unmapped": unmapped}


def write_materials(ctx: Ctx, sv: Survey, tg: Dict[str, Any], drift: Optional[Dict[str, Any]], folder: Path) -> str:
    """Кладёт в folder/.sverka/ диффы для модели (у неё нет Bash) и возвращает текст выжимки для промпта.

    Порядок: что сверять (внутренние документы, тексты для людей) — первым и целиком; список коммитов — последним,
    и под предел digest_limit сокращается только он (диффы всех коммитов всё равно лежат в .sverka/diffs/).
    """
    mat = folder / ".sverka"
    (mat / "diffs").mkdir(parents=True, exist_ok=True)
    limit = int(ctx.cfg["diff_limit"])
    commits = []
    for c in sv.commits:
        commits.append(f"- {c['sha'][:9]} {c['subject']} — файлы: {', '.join(c['files'][:15])}"
                       + (" …" if len(c["files"]) > 15 else ""))
        code = [f for f in c["files"] if is_code(f)]
        if code:
            diff = git(sv.repo, "show", "--format=", c["sha"], "--", *code)
            (mat / "diffs" / f"{c['sha'][:9]}.diff").write_text(diff[:limit], encoding="utf-8")
    lines = [f"Проект: {sv.name}; ветка {sv.ref} @ {sv.head[:12]}; изменения с {sv.base[:12]}.", "",
             "## Внутренние документы (правишь сама, если код сделал текст неверным)"]
    rows = {r["page"]: r for r in (drift or {}).get("pages", [])}
    for path, why in sorted(tg["internal"].items()):
        lines.append(f"- {path}: {'; '.join(why)}")
        row = rows.get(path)
        if row and row["anchors"] and row["cursor"]:
            diff = git(sv.repo, "diff", row["cursor"], sv.head, "--", *row["anchors"])
            if diff.strip():
                name = path.replace("/", "__") + ".diff"
                (mat / "diffs" / name).write_text(diff[:limit], encoding="utf-8")
                lines.append(f"  дифф якорей с прошлой сверки: .sverka/diffs/{name}")
            else:   # пустой файл модель принимала за поломку выжимки (пробная ночь 11.12.2026)
                lines.append("  якоря страницы с прошлой сверки не менялись — сверяй по текущему коду")
    lines += ["", "## Тексты для людей (только карточки, по одной на файл)"]
    for gid, entry in sorted(tg["people"].items()):
        lines.append(f"- группа {gid}: файлы {', '.join(entry['files'])}; задевший код: {', '.join(entry['why'][:20])}")
    lines += ["", f"## Коммиты ({len(commits)}; диффы кода — .sverka/diffs/<первые 9 знаков sha>.diff)"]
    text = "\n".join(lines) + "\n"
    room = int(ctx.cfg["digest_limit"]) - len(text) - 120   # запас на строку «ещё N коммитов»
    shown: List[str] = []
    for line in commits:
        if len(line) + 1 > room:
            break
        shown.append(line)
        room -= len(line) + 1
    if len(shown) < len(commits):
        shown.append(f"… ещё {len(commits) - len(shown)} коммит(ов) не поместились в выжимку — их диффы тоже лежат в .sverka/diffs/")
    return text + "\n".join(shown)
