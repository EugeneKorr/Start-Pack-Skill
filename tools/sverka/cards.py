"""Карточки правок текстов для людей: отбор (не больше max_cards открытых), срок, ответы Евгения."""
from __future__ import annotations

import re
from datetime import timedelta
from typing import Any, Callable, Dict, List, Tuple

from common import now_iso, now_utc, parse_iso

MONEY_RE = re.compile(r"(?i)€|eur|цен|стоим|тариф|скидк|возврат|оплат|срок|дн[её]й|часов")
OPEN = ("open", "merging")


def money(card: Dict[str, Any]) -> int:
    """Сколько денежных и сроковых слов в правке — такие карточки идут раньше в своей группе."""
    return len(MONEY_RE.findall(card.get("before", "") + " " + card.get("after", "")))


def open_count(state: Dict[str, Any]) -> int:
    return sum(1 for c in state["cards"].values() if c["status"] in OPEN)


def select(cards: List[Dict[str, Any]], rank: Callable[[Dict[str, Any]], int], slots: int
           ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """(в черновики PR, ждут следующей недели): порядок — rank группы, затем «денежность», затем файл."""
    ordered = sorted(cards, key=lambda c: (rank(c), -money(c), c["file"]))
    slots = max(0, slots)
    return ordered[:slots], ordered[slots:]


def expired(state: Dict[str, Any], ttl_days: int) -> List[str]:
    """id открытых карточек старше ttl_days."""
    edge = now_utc() - timedelta(days=ttl_days)
    return [cid for cid, c in state["cards"].items() if c["status"] == "open" and parse_iso(c["created"]) < edge]


def revisit_entry(card: Dict[str, Any], reason: str, comment: str = "") -> Dict[str, Any]:
    """Запись очереди «вернуться к карточке» для промпта следующей ночи."""
    return {"file": card["file"], "group": card["group"], "before": card["before"], "after": card["after"],
            "reason": reason, "comment": comment}


def apply_answer(state: Dict[str, Any], cid: str, answer: str, comment: str) -> str:
    """Записывает ответ в состояние; возвращает действие с PR: ready-merge | close | none.

    да → merging (сервер страницы переводит PR в готовый и вливает после проверок);
    нет → rejected + отпечаток; поправлю → fix + очередь revisit с комментарием (PR закрывается).
    """
    card = state["cards"].get(cid)
    if not card or card["status"] not in ("open",):
        return "none"
    card["answered"] = now_iso()
    card["comment"] = comment
    if answer == "yes":
        card["status"] = "merging"
        return "ready-merge"
    if answer == "no":
        card["status"] = "rejected"
        if card["fp"] not in state["rejected"]:
            state["rejected"].append(card["fp"])
        return "close"
    if answer == "fix":
        card["status"] = "fix"
        state["revisit"].setdefault(card["project"], []).append(revisit_entry(card, "поправлю", comment))
        return "close"
    return "none"
