"""Отчёт ночи reports/<дата>.md и напоминание (Напоминания → iPhone, уведомление Мака)."""
from __future__ import annotations

import subprocess
from datetime import datetime
from typing import Any, Dict, List


def _short(items: List[str], n: int = 20) -> str:
    return ", ".join(items[:n]) + (f" … ещё {len(items) - n}" if len(items) > n else "")


def render(night: Dict[str, Any]) -> str:
    """Отчёт для человека: итог одной строкой, затем по проектам, уборка, ошибки."""
    t = night["totals"]
    out = [f"# Сверка {night['date']} · режим {night['mode']}", "",
           f"**Итог:** влито PR {t['merged']}, новых карточек {t['cards']}, ждут следующей недели {t['waiting']}, "
           f"удалено рабочих копий {t['removed']}, ошибок {t['errors']}, расход модели ≈ {t['cost_usd']:.2f} $ "
           f"(в пересчёте по ценам API; по подписке — доля окна).", ""]
    if night.get("preflight"):
        out += ["## Предполётная проверка", ""] + [f"• {x}" for x in night["preflight"]] + [""]
    for p in night["projects"]:
        out += [f"## {p['name']}", ""]
        out.append(f"• коммитов с прошлой сверки: {p['commits']}; файлов кода не по карте: "
                   f"{_short(p.get('unmapped', [])) or 'нет'}")
        if p.get("drift"):
            out.append(f"• wiki-drift: {p['drift']}")
        if p.get("model"):
            m = p["model"]
            out.append(f"• модель: {'ок' if m['ok'] else 'сбой — ' + str(m['error'])}; ходов {m['turns']}, "
                       f"≈ {m['cost_usd']:.2f} $, отказов в правах {len(m['denials'])}")
        for line in p.get("lines", []):
            out.append(f"• {line}")
        for c in p.get("cards", []):
            out += [f"• карточка {c['group']} `{c['file']}` — {c.get('status', 'черновик')}"
                    + (f" {c['url']}" if c.get("url") else ""),
                    f"    было: «{c['before'][:300]}»", f"    стало: «{c['after'][:300]}»",
                    f"    причина: {str(c.get('commit') or '')[:9]} {c.get('why') or ''}",
                    f"    тест: {c.get('test_file') or 'нет'} — {c.get('test_note', '')}"]
        for d in p.get("dropped", []):
            out.append(f"• отброшено `{d['card'].get('file')}`: {d['reason']}")
        for n in p.get("notes", []):
            out.append(f"• заметка модели: {n}")
        out.append("")
    cl = night.get("cleanup", {})
    if cl:
        out += ["## Уборка рабочих копий", ""]
        for w in cl.get("removed", []):
            out.append(f"• {'удалена' if w.get('removed') else 'НЕ удалена (git отказал)'}: {w['path']} ({w.get('size', '')})")
        for w in cl.get("candidates", []):
            out.append(f"• удалила бы (dry): {w['path']} ({w.get('size', '')})")
        keep = cl.get("keep", [])
        out.append(f"• оставлены: {len(keep)}")
        for w in keep[:40]:
            out.append(f"    {w['path']}: {'; '.join(w.get('reasons', [])) or w.get('verdict', '')}")
        out.append("")
    if night.get("errors"):
        out += ["## Ошибки", ""] + [f"• {e}" for e in night["errors"]] + [""]
    return "\n".join(out)


def summary_line(night: Dict[str, Any], port: int) -> str:
    t = night["totals"]
    return (f"Сверка: влито {t['merged']}, карточек {t['cards']}, удалено копий {t['removed']}, "
            f"ошибок {t['errors']}. Карточки: http://127.0.0.1:{port}/")


def remind(text: str, loud: bool = True) -> None:
    """Запись в «Напоминания» на сегодня 09:00 (уходит на iPhone) + уведомление Мака (как clean-mac/remind.py).

    loud=False (решение Евгения 11.12.2026: нечего делать) — только уведомление Мака, без записи на iPhone.
    """
    now = datetime.now()
    safe = text.replace("\\", "\\\\").replace('"', '\\"')
    script = f'''
tell application "Reminders"
  set d to current date
  set year of d to {now.year}
  set month of d to {now.month}
  set day of d to {now.day}
  set hours of d to 9
  set minutes of d to 0
  set seconds of d to 0
  make new reminder at end of default list with properties {{name:"Сверка документации", body:"{safe}", due date:d, remind me date:d}}
end tell'''
    cmds = [["osascript", "-e", f'display notification "{safe}" with title "Сверка"']]
    if loud:
        cmds.insert(0, ["osascript", "-e", script])
    for cmd in cmds:
        try:   # запрос разрешения «управлять Напоминаниями» у launchd-задачи некому нажать — не висим
            subprocess.run(cmd, check=False, capture_output=True, timeout=60)
        except subprocess.TimeoutExpired:
            print("напоминание не поставлено: osascript не ответил за 60 с (разрешение «Автоматизация»?)")
