"""Проверка правок модели до публикации: какие файлы тронуты, карточки, правила текстов, секреты."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

from common import git
from projcfg import group_of, is_internal, match

SECRET_RES = [
    ("ключ Anthropic", re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}")),
    ("ключ OpenAI/OpenRouter", re.compile(r"sk-(?!ant-)(?:or-|proj-)?[A-Za-z0-9_-]{32,}")),
    ("токен GitHub", re.compile(r"(?:ghp|gho|ghs|ghu)_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}")),
    ("ключ AWS", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("закрытый ключ", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("токен Slack", re.compile(r"xox[abprs]-[A-Za-z0-9-]{10,}")),
    ("токен Telegram-бота", re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b")),
    ("JWT", re.compile(r"eyJ[A-Za-z0-9_-]{15,}\.eyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{10,}")),
    ("пароль в строке", re.compile(r"(?i)(?:password|passwd|secret|api_key|apikey|token)\s*[:=]\s*['\"]?(?=[A-Za-z0-9_+/=.-]*\d)"
                                   r"(?=[A-Za-z0-9_+/=.-]*[A-Za-z])[A-Za-z0-9_+/=.-]{16,}")),
]
CARRIER_RE = re.compile(r"(?i)\b(?:correos|gls|seur|mrw|dhl|ups|fedex|nacex|ctt|inpost|packlink|sendcloud)\b")
COURIER_RE = re.compile(r"(?i)курьер")
SHA_RE = re.compile(r"[0-9a-f]{7,40}")
VY_RE = re.compile(r"(?<=[^.!?\s]\s)(?:Вы|Вас|Вам|Вами|Ваш\w*)\b")


def secret_hits(patch: str) -> List[str]:
    """Названия шаблонов секретов в добавленных строках патча."""
    added = "\n".join(x[1:] for x in patch.split("\n") if x.startswith("+") and not x.startswith("+++"))
    return [name for name, rx in SECRET_RES if rx.search(added)]


def fingerprint(file: str, before: str, after: str) -> str:
    """Отпечаток правки: «нет» Евгения запоминается по нему, та же правка больше не предлагается."""
    return hashlib.sha256(f"{file}\0{before}\0{after}".encode("utf-8")).hexdigest()[:16]


def patch_sides(patch: str) -> Tuple[str, str]:
    """(удалённые строки, добавленные строки) патча — то, что на самом деле уйдёт в PR."""
    rows = patch.split("\n")
    minus = "\n".join(x[1:] for x in rows if x.startswith("-") and not x.startswith("---"))
    plus = "\n".join(x[1:] for x in rows if x.startswith("+") and not x.startswith("+++"))
    return minus, plus


def rule_violations(card: Dict[str, Any], rules: List[str], patch: str = "") -> List[str]:
    """Правила текстов: правка не должна добавлять запрещённое. Считаем по строкам патча (весь файл), а не по
    цитатам модели; без патча (тесты) — по «было/стало»."""
    before, after = patch_sides(patch) if patch else (card.get("before", ""), card.get("after", ""))
    bad: List[str] = []
    if "parcelo-bez-perevozchika" in rules and card.get("group") != "staff" and \
            len(CARRIER_RE.findall(after)) > len(CARRIER_RE.findall(before)):
        bad.append("назван перевозчик в тексте для клиентов")
    if "vega-bez-kurerov" in rules and len(COURIER_RE.findall(after)) > len(COURIER_RE.findall(before)):
        bad.append("«курьер» в текстах Vega")
    if "roman-na-vy" in rules and "Роман" in after and len(VY_RE.findall(after)) > len(VY_RE.findall(before)):
        bad.append("«Вы» с заглавной в обращении к Роману")
    return bad


def validate(answer: Dict[str, Any], patches: Dict[str, str], cfg: Dict[str, Any], tg: Dict[str, Any],
             repo: Path, ref: str, folder: Path, rejected: List[str]) -> Dict[str, Any]:
    """Разбирает правки модели.

    fatal — нельзя публиковать ничего по проекту (тронут лишний файл, секрет, текст для людей без карточки);
    internal — внутренние файлы для одного PR; checked — внутренние документы, которые модель проверила
    (для отметки wiki-drift); cards — карточки с патчами; dropped — отброшенные карточки с причиной.
    """
    res: Dict[str, Any] = {"fatal": [], "internal": [], "checked": [], "cards": [], "dropped": [],
                           "notes": list(answer.get("notes", [])), "patches": patches}
    cards = []
    for raw in answer.get("cards") or []:
        if isinstance(raw, dict) and raw.get("file"):
            card = dict(raw)   # модель может вернуть null или число — дальше везде ждём строки
            for key in ("file", "group", "before", "after", "commit", "why", "test_note"):
                card[key] = "" if card.get(key) is None else str(card[key])
            if not SHA_RE.fullmatch(card["commit"].strip()):
                # «неизвестен» и прочий текст вместо sha: отчёт резал его до 9 знаков, страница строила битую ссылку
                card["commit"] = ""
            card["test_file"] = str(card["test_file"]) if card.get("test_file") else None
            cards.append(card)
    card_files = {c["file"] for c in cards}
    test_files = {c["test_file"] for c in cards if c.get("test_file")}
    claimed = {i["file"] for i in answer.get("internal", []) if isinstance(i, dict) and i.get("file")}
    for path, patch in patches.items():
        hits = secret_hits(patch)
        if hits:
            res["fatal"].append(f"{path}: похоже на секрет ({', '.join(hits)})")
        if is_internal(path, cfg):
            res["internal"].append(path)
            if path not in tg["internal"]:
                res["notes"].append(f"{path}: правка вне списка выжимки (внутренний документ — допускаю)")
        elif group_of(path, cfg):
            if path not in card_files:
                res["fatal"].append(f"{path}: текст для людей изменён без карточки")
        elif path in test_files and match(path, cfg["test_globs"]):
            continue
        else:
            res["fatal"].append(f"{path}: файл вне разрешённых (не internal, не группа для людей, не тест)")
    res["checked"] = sorted(p for p in claimed if p in tg["internal"])
    for card in cards:
        path, gid = card["file"], card.get("group", "")
        reason = None
        if path not in patches:
            reason = "файл не менялся"
        elif group_of(path, cfg) != gid or gid not in tg["people"]:
            reason = f"группа {gid!r} не совпадает с файлом или не задета кодом"
        elif not card["before"].strip() or not card["after"].strip() or card["before"] == card["after"]:
            reason = "пустые или одинаковые цитаты «было/стало»"
        elif card.get("before", "") not in git(repo, "show", f"{ref}:{path}"):
            reason = "цитаты «было» нет в файле на origin"
        elif card.get("after", "") not in (folder / path).read_text(encoding="utf-8", errors="replace"):
            reason = "цитаты «стало» нет в изменённом файле"
        elif card.get("test_file") and card["test_file"] not in patches:
            reason = "тест указан, но файла теста нет"
        else:
            bad = rule_violations(card, cfg["text_rules"], patches[path])
            fp = fingerprint(path, card.get("before", ""), card.get("after", ""))
            if bad:
                reason = "нарушает правила: " + "; ".join(bad)
            elif fp in rejected:
                reason = "Евгений уже отклонил эту правку"
        if reason:
            res["dropped"].append({"card": card, "reason": reason})
            continue
        card = dict(card)
        card["fp"] = fingerprint(path, card.get("before", ""), card.get("after", ""))
        files = [path] + ([card["test_file"]] if card.get("test_file") else [])
        card["patches"] = [patches[f] for f in files]
        card["diff"] = "\n".join(card["patches"])   # страница показывает весь дифф PR, не только цитаты модели
        res["cards"].append(card)
    return res


def split_fatal(res: Dict[str, Any]) -> Tuple[bool, List[str]]:
    """(можно ли публиковать, причины запрета)."""
    return (not res["fatal"], res["fatal"])
