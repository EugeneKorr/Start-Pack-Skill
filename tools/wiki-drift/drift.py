#!/usr/bin/env python3
"""Проверка «страница вики отстала от кода» (спек chat-memory docs/specs/2026-12-11-wiki-yakorya.md).

Якоря — пути к файлам кода из текста страницы (+ drift_add, − drift_skip, − anchor_ignore).
Точка отсчёта — verified_commit (если он предок проверяемой ветки), иначе последний коммит страницы.
Всё читается из origin/<ветка>, не из рабочей папки. Только стандартная библиотека и git.

Рубильник: файл wiki/.drift.json в origin/<ветка> (нет там — в рабочей папке). Нет файла — проверка выключена (выход 0, без fetch).

Запуск:
    python3 -I drift.py [--repo PATH] [--json] [--pages P ...] [--paths F ...] [--since ISO] [--ref REF] [--no-fetch]
    python3 -I drift.py stamp PAGE ... [--repo PATH] [--ref REF]      # в рабочей копии агента
    python3 -I drift.py fields PAGE ... [--repo PATH] [--ref REF]     # поля сверки не потеряны?
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

CONFIG = "wiki/.drift.json"
DEFAULT_EXT = ["py", "sql", "js", "ts", "tsx", "jsx", "sh", "toml", "html", "css", "json", "jsonl", "yml", "yaml"]
DEFAULT_FIX_LIMIT = 5
DEFAULT_DIFF_LIMIT = 400
DOMAIN_RE = re.compile(r"\.(?:com|org|net|es|ru|io|dev|app|eu|info|co|me)$")  # первый сегмент «www.x.es/…» — сайт без https://
FIELDS = ("verified_commit", "verified_at", "drift_add", "drift_skip")
COMMENT_RE = re.compile(r"<!--\s*(verified_commit|drift_add|drift_skip)\s*:\s*(.*?)\s*-->")


def git(repo: Path, *args: str, check: bool = False) -> str:
    """Запускает git в репозитории и возвращает stdout без хвостовых пробелов."""
    res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {res.stderr.strip()}")
    return res.stdout.rstrip("\n") if res.returncode == 0 else ""


def load_config(repo: Path, ref: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Читает wiki/.drift.json из ref (папка может стоять на старом коммите), иначе из рабочей папки; нет — None."""
    raw = git(repo, "show", f"{ref}:{CONFIG}") if ref else ""
    if not raw:
        path = repo / CONFIG
        if not path.is_file():
            return None
        raw = path.read_text(encoding="utf-8")
    cfg = json.loads(raw)
    cfg.setdefault("include", ["wiki/*.md"])
    cfg.setdefault("exclude", [])
    cfg.setdefault("extensions", DEFAULT_EXT)
    cfg.setdefault("anchor_ignore", [])
    cfg.setdefault("fix_limit", DEFAULT_FIX_LIMIT)
    cfg.setdefault("diff_limit", DEFAULT_DIFF_LIMIT)
    return cfg


def resolve_ref(repo: Path, ref: Optional[str], fetch: bool) -> Tuple[str, str]:
    """Возвращает (ref, пометка): origin/<основная ветка>; без origin — HEAD с пометкой."""
    if ref:
        return ref, ""
    note = ""
    if fetch and git(repo, "remote"):
        try:
            ok = subprocess.run(["git", "-C", str(repo), "fetch", "-q"], capture_output=True, timeout=60).returncode == 0
        except subprocess.TimeoutExpired:
            ok = False
        if not ok:
            note = "fetch не удался — счёт по локальной копии origin"
    head = git(repo, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD")
    for cand in (head, "origin/main", "origin/master"):
        if cand and git(repo, "rev-parse", "-q", "--verify", cand):
            return cand, note
    return "HEAD", "нет origin — счёт по локальной ветке"


def ext_pattern(exts: Sequence[str]) -> re.Pattern[str]:
    """Регулярка путей; расширения от длинного к короткому (.tsx раньше .ts, .jsonl раньше .json)."""
    alt = "|".join(re.escape(e) for e in sorted(set(exts), key=len, reverse=True))
    return re.compile(
        r"(?<![\w/.:<*~-])((?:[\w.-]+/)+[\w.-]+\.(?:" + alt + r"))(?![\w*>])((?::\d+)|(?:#L\d+))?"
    )


def extract_refs(text: str, pattern: re.Pattern[str]) -> Dict[str, bool]:
    """Пути из текста → {путь: есть ли ссылка с номером строки}. private/, ~/, абсолютные, ссылки http и домены без схемы не берёт."""
    out: Dict[str, bool] = {}
    for m in pattern.finditer(text):
        path = m.group(1)
        if DOMAIN_RE.search(path.split("/", 1)[0]):
            continue
        before = text[max(0, m.start() - 8):m.start()]
        if path.startswith(("private/", "./private/")) or "://" in before or before.endswith(("/", "~")):
            continue
        path = path[2:] if path.startswith("./") else path
        out[path] = out.get(path, False) or bool(m.group(2))
    return out


def resolve_path(path: str, files: Set[str], by_tail: Dict[str, List[str]]) -> Tuple[str, Optional[str]]:
    """Ищет файл: от корня, затем по хвосту. Возвращает (вид, путь): exact|tail|ambiguous|broken."""
    if path in files:
        return "exact", path
    cands = by_tail.get(path.rsplit("/", 1)[-1], [])
    hits = [f for f in cands if f.endswith("/" + path)]
    if len(hits) == 1:
        return "tail", hits[0]
    if len(hits) > 1:
        return "ambiguous", None
    return "broken", None


def _split_list(raw: str) -> List[str]:
    raw = raw.strip().strip("[]")
    return [x.strip().strip("'\"") for x in raw.split(",") if x.strip().strip("'\"")]


def parse_meta(text: str) -> Dict[str, Any]:
    """Поля сверки из шапки (frontmatter) или из строк-комментариев <!-- поле: значение -->."""
    meta: Dict[str, Any] = {"verified_commit": "", "verified_at": "", "drift_add": [], "drift_skip": []}
    lines = text.split("\n")
    if lines and lines[0].strip() == "---":
        for line in lines[1:]:
            if line.strip() == "---":
                break
            key, sep, val = line.partition(":")
            key = key.strip()
            if sep and key in FIELDS:
                meta[key] = _split_list(val) if key.startswith("drift_") else val.strip().strip("'\"")
    for m in COMMENT_RE.finditer(text):
        key, val = m.group(1), m.group(2)
        if key == "verified_commit":
            parts = [p.strip() for p in val.split("·")]
            meta["verified_commit"] = parts[0]
            for p in parts[1:]:
                if p.startswith("verified_at:"):
                    meta["verified_at"] = p.split(":", 1)[1].strip()
        else:
            meta[key] = _split_list(val)
    return meta


def list_pages(repo: Path, ref: str, cfg: Dict[str, Any]) -> List[str]:
    """Страницы из include минус exclude по дереву ref."""
    files = git(repo, "ls-tree", "-r", "--name-only", ref).split("\n")
    pages = [f for f in files if f.endswith(".md") and any(fnmatch.fnmatch(f, g) for g in cfg["include"])]
    return [p for p in pages if not any(fnmatch.fnmatch(p, g) for g in cfg["exclude"])]


def is_ancestor(repo: Path, commit: str, ref: str) -> bool:
    """Коммит есть в истории ref."""
    return subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", commit, ref],
                          capture_output=True).returncode == 0


def changed_since(repo: Path, ref: str, since: str) -> Set[str]:
    """Файлы, менявшиеся коммитами ref с момента since (полное время ISO, не дата)."""
    out = git(repo, "log", f"--since={since}", "--name-only", "--format=", ref)
    return {x for x in out.split("\n") if x}


def repo_prefixes(repo: Path) -> Tuple[str, ...]:
    """Префиксы «<папка>/» для путей вида chat-memory/tools/x.py: имя рабочей папки и имя основной (для worktree)."""
    common = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    names = [repo.name] + ([Path(common).parent.name] if common else [])
    return tuple(dict.fromkeys(n + "/" for n in names))


def check_page(repo: Path, ref: str, page: str, cfg: Dict[str, Any], files: Set[str],
               by_tail: Dict[str, List[str]], pattern: re.Pattern[str],
               prefixes: Tuple[str, ...] = ()) -> Dict[str, Any]:
    """Пометка одной страницы: fresh | lag | broken (+ fragile, ambiguous, invalid_stamp)."""
    text = git(repo, "show", f"{ref}:{page}")
    meta = parse_meta(text)
    refs = extract_refs(text, pattern)
    for extra in meta["drift_add"]:
        refs.setdefault(extra, False)
    anchors: Dict[str, bool] = {}
    broken: List[str] = []
    ambiguous: List[str] = []
    for raw, line_ref in refs.items():
        for pf in prefixes or (repo.name + "/",):  # «chat-memory/tools/x.py» — путь от папки выше
            if raw.startswith(pf):
                raw = raw[len(pf):]
                break
        while raw.startswith("../"):  # относительная ссылка markdown из wiki/ на файл выше: ../backend/x.ts
            raw = raw[3:]
        if raw.startswith("private/") or raw in meta["drift_skip"]:
            continue
        kind, real = resolve_path(raw, files, by_tail)
        if kind == "broken":
            broken.append(raw)
        elif kind == "ambiguous":
            ambiguous.append(raw)
        elif real and real not in meta["drift_skip"] and not any(fnmatch.fnmatch(real, g) for g in cfg["anchor_ignore"]):
            anchors[real] = anchors.get(real, False) or line_ref
    stamp = meta["verified_commit"]
    invalid = bool(stamp) and not is_ancestor(repo, stamp, ref)
    cursor = stamp if stamp and not invalid else git(repo, "log", "-1", "--format=%H", ref, "--", page)
    commits: Dict[str, List[str]] = {}
    diff_lines = 0
    if anchors and cursor:
        log = git(repo, "log", "--format=%x00%h %s", "--name-only", f"{cursor}..{ref}", "--", *sorted(anchors))
        for block in log.split("\x00")[1:]:
            head, *names = [x for x in block.split("\n") if x]
            for name in names:
                if name in anchors:
                    commits.setdefault(name, []).append(head if len(head) <= 90 else head[:89] + "…")
        stat = git(repo, "diff", "--numstat", cursor, ref, "--", *sorted(anchors))
        for row in stat.split("\n"):
            parts = row.split("\t")
            if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
                diff_lines += int(parts[0]) + int(parts[1])
    lag = len({c for lst in commits.values() for c in lst})
    status = "broken" if broken else "lag" if lag else "fresh"
    return {
        "page": page, "status": status, "lag": lag, "diff_lines": diff_lines,
        "anchors": sorted(anchors), "commits": {k: v[:3] for k, v in sorted(commits.items())},
        "broken": sorted(broken), "ambiguous": sorted(ambiguous),
        "fragile": sorted(a for a, lr in anchors.items() if lr and a in commits),
        "stamped": bool(stamp) and not invalid, "invalid_stamp": invalid,
        "cursor": cursor[:12],
    }


def report(repo: Path, cfg: Dict[str, Any], ref: str, pages: Optional[List[str]], paths: Optional[Set[str]]) -> List[Dict[str, Any]]:
    """Проверяет страницы; pages — только эти; paths — только страницы с этими файлами среди якорей."""
    all_pages = list_pages(repo, ref, cfg)
    if pages is not None:
        wanted = {p[2:] if p.startswith("./") else p for p in pages}
        all_pages = [p for p in all_pages if p in wanted]
    files = set(git(repo, "ls-tree", "-r", "--name-only", ref).split("\n"))
    by_tail: Dict[str, List[str]] = {}
    for f in files:
        by_tail.setdefault(f.rsplit("/", 1)[-1], []).append(f)
    pattern = ext_pattern(cfg["extensions"])
    prefixes = repo_prefixes(repo)
    rows = [check_page(repo, ref, p, cfg, files, by_tail, pattern, prefixes) for p in all_pages]
    rows = [r for r in rows if r["anchors"] or r["broken"]]
    if paths is not None:
        rows = [r for r in rows if set(r["anchors"]) & paths]
    order = {"broken": 0, "lag": 1, "fresh": 2}
    rows.sort(key=lambda r: (order[r["status"]], -r["lag"], r["page"]))
    return rows


def render(rows: List[Dict[str, Any]], note: str) -> str:
    """Текст для человека: сводка и список, самые отставшие первыми."""
    lag = sum(r["status"] == "lag" for r in rows)
    broken = sum(r["status"] == "broken" for r in rows)
    out = [f"вики и код: страниц с якорями {len(rows)}, отстали {lag}, битых {broken}" + (f" ({note})" if note else "")]
    for r in rows:
        if r["status"] == "fresh" and not r["fragile"] and not r["invalid_stamp"]:
            continue
        mark = {"broken": "🔴", "lag": "⚠️", "fresh": "✅"}[r["status"]]
        line = f"{mark} {r['page']}"
        if r["lag"]:
            line += f" — отстала на {r['lag']} коммит(ов), изменений {r['diff_lines']} строк"
        if r["broken"]:
            line += f" — битые ссылки: {', '.join(r['broken'])}"
        if r["invalid_stamp"]:
            line += " — отметка недействительна (коммита нет в ветке)"
        out.append(line)
        for f, cs in r["commits"].items():
            out.append(f"    {f}: " + "; ".join(cs))
        if r["fragile"]:
            out.append(f"    · хрупкие ссылки с номером строки: {', '.join(r['fragile'])}")
    return "\n".join(out)


def madrid_date() -> str:
    """Дата по Мадриду без zoneinfo (Python 3.9 на Mac без tzdata): CET/CEST по правилу ЕС."""
    now = datetime.now(timezone.utc)
    year = now.year
    def last_sunday(month: int) -> datetime:
        d = datetime(year, month + 1, 1, 1, tzinfo=timezone.utc) - timedelta(days=1)
        return d - timedelta(days=(d.weekday() + 1) % 7)
    summer = last_sunday(3) <= now < last_sunday(10)
    return (now + timedelta(hours=2 if summer else 1)).strftime("%Y-%m-%d")


def set_stamp(text: str, commit: str, day: str) -> str:
    """Ставит verified_commit/verified_at: в шапку, если она есть, иначе строкой-комментарием в конце. updated не трогает."""
    lines = text.split("\n")
    if lines and lines[0].strip() == "---" and "---" in [l.strip() for l in lines[1:]]:
        end = 1 + [l.strip() for l in lines[1:]].index("---")
        head = [l for l in lines[1:end] if l.partition(":")[0].strip() not in ("verified_commit", "verified_at")]
        head += [f"verified_commit: {commit}", f"verified_at: {day}"]
        return "\n".join([lines[0]] + head + lines[end:])
    body = re.sub(r"\n?<!--\s*verified_commit\s*:.*?-->[ \t]*", "", text).rstrip("\n")
    return body + f"\n\n<!-- verified_commit: {commit} · verified_at: {day} -->\n"


def cmd_stamp(repo: Path, ref: str, pages: List[str]) -> int:
    """Отметка сверки на базе рабочей копии агента (merge-base HEAD ref) — то, что агент реально читал."""
    base = git(repo, "merge-base", "HEAD", ref)
    if not base:
        print(f"drift: нет общей базы HEAD и {ref} — отметку не ставлю", file=sys.stderr)
        return 1
    day = madrid_date()
    for page in pages:
        path = repo / page
        path.write_text(set_stamp(path.read_text(encoding="utf-8"), base, day), encoding="utf-8")
        print(f"отметка: {page} → {base[:12]} ({day})")
    return 0


def cmd_fields(repo: Path, ref: str, pages: List[str]) -> int:
    """Предупреждает, если в рабочей копии у страницы пропали поля сверки, которые были в ref."""
    lost = 0
    for page in pages:
        old = parse_meta(git(repo, "show", f"{ref}:{page}"))
        path = repo / page
        new = parse_meta(path.read_text(encoding="utf-8")) if path.is_file() else {k: "" for k in FIELDS}
        gone = [k for k in FIELDS if old.get(k) and not new.get(k)]
        if gone:
            lost += 1
            print(f"⚠️ {page}: поля сверки потеряны: {', '.join(gone)}")
    if not lost:
        print("поля сверки на месте")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    """Точка входа; при выключенной проверке или сбое git — сообщение и выход 0 (передача дел не ломается)."""
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv.pop(0) if argv and argv[0] in ("stamp", "fields", "report") else "report"
    ap = argparse.ArgumentParser(prog=f"drift.py {cmd}")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--ref")
    if cmd == "report":
        ap.add_argument("--json", action="store_true")
        ap.add_argument("--pages", nargs="*")
        ap.add_argument("--paths", nargs="*")
        ap.add_argument("--since")
        ap.add_argument("--no-fetch", action="store_true")
    else:
        ap.add_argument("pages", nargs="+")
    args = ap.parse_args(argv)
    repo = Path(git(Path(args.repo), "rev-parse", "--show-toplevel") or args.repo)
    try:
        local_ref = resolve_ref(repo, args.ref, fetch=False)[0]
        cfg = load_config(repo, local_ref)
        if cfg is None:
            print(f"drift: выключено (нет {CONFIG})")
            return 0
        if cmd == "stamp":
            return cmd_stamp(repo, local_ref, args.pages)
        if cmd == "fields":
            return cmd_fields(repo, local_ref, args.pages)
        ref, note = resolve_ref(repo, args.ref, fetch=not args.no_fetch)
        cfg = load_config(repo, ref) or cfg
        paths: Optional[Set[str]] = set(args.paths) if args.paths is not None else None
        if args.since:
            since_files = changed_since(repo, ref, args.since)
            paths = since_files if paths is None else paths & since_files
        rows = report(repo, cfg, ref, args.pages, paths)
        if args.json:
            print(json.dumps({"ref": ref, "note": note, "fix_limit": cfg["fix_limit"],
                              "diff_limit": cfg["diff_limit"], "pages": rows}, ensure_ascii=False, indent=1))
        else:
            print(render(rows, note))
        return 0
    except Exception as exc:  # noqa: BLE001 — передача дел не должна падать из-за проверки
        print(f"drift: сбой проверки, шаг пропущен: {exc}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
