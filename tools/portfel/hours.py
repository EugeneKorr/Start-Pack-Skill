"""Часы работы сессий Claude Code: по папкам журналов за N дней или по одному журналу.

Запуск:
    python3 -I ~/.claude/tools/portfel/hours.py                 # 30 дней, по папкам
    python3 -I ~/.claude/tools/portfel/hours.py --days 7
    python3 -I ~/.claude/tools/portfel/hours.py --file <журнал.jsonl>   # одна сессия целиком

Мера: внутри одного журнала складываются промежутки между соседними записями
не длиннее IDLE секунд. Это время работы сессий, а не время человека:
параллельные сессии складываются. Нужна разделу «Зачем и счёт» записки
передачи дел (/handoff-ingest, /handoff-query). Рубильник: удалить папку
~/.claude/tools/portfel/ — раскладчик напишет «часы не посчитаны».
"""

from __future__ import annotations

import argparse
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path.home() / ".claude" / "projects"
IDLE = 300
TS_RE = re.compile(rb'"timestamp":"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)')


def session_hours(path: Path, cutoff: datetime | None = None) -> float:
    """Вернуть часы работы одного журнала сессии.

    Args:
        path: Журнал сессии (.jsonl).
        cutoff: Учитывать записи не раньше этого момента (UTC); None — все.

    Returns:
        Сумма промежутков между соседними записями не длиннее IDLE, в часах.
    """
    stamps: list[datetime] = []
    with path.open("rb") as fh:
        for line in fh:
            found = TS_RE.findall(line)
            if not found:
                continue
            ts = datetime.strptime(found[-1].decode(), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
            if cutoff is None or ts >= cutoff:
                stamps.append(ts)
    stamps.sort()
    total = sum(g for g in ((b - a).total_seconds() for a, b in zip(stamps, stamps[1:])) if g <= IDLE)
    return total / 3600


def main() -> None:
    """Разобрать аргументы и напечатать часы."""
    parser = argparse.ArgumentParser(description="Часы работы сессий Claude Code")
    parser.add_argument("--file", type=Path, help="журнал одной сессии: печатает одно число часов")
    parser.add_argument("--days", type=int, default=30, help="за сколько последних дней считать по папкам")
    args = parser.parse_args()
    if args.file:
        print(f"{session_hours(args.file):.1f}")
        return
    cutoff = datetime.now(timezone.utc) - timedelta(days=args.days)
    limit = time.time() - (args.days + 1) * 86400
    home = str(Path.home()).replace("/", "-")
    hours: dict[str, float] = defaultdict(float)
    count: dict[str, int] = defaultdict(int)
    for folder in sorted(ROOT.iterdir()):
        if not folder.is_dir():
            continue
        name = folder.name.removeprefix(home).lstrip("-") or "(домашняя папка)"
        for journal in folder.glob("*.jsonl"):
            if journal.stat().st_mtime < limit:
                continue
            h = session_hours(journal, cutoff)
            if h > 0:
                hours[name] += h
                count[name] += 1
    total = sum(hours.values()) or 1.0
    for name, h in sorted(hours.items(), key=lambda kv: -kv[1]):
        print(f"{h:7.1f} ч | {count[name]:3d} сессий | {100 * h / total:4.1f} % | {name}")
    print(f"{sum(hours.values()):7.1f} ч всего за {args.days} дней")


if __name__ == "__main__":
    main()
