#!/usr/bin/env python3
"""Скользящий прогрев кэша (/warm): состояние, расписание и решение «пинг или пропуск».

Схема с 14.12.2026 — цепочка РАЗОВЫХ таймеров (`chain`): /warm ставит один разовый таймер на +55 мин; каждый пинг
сам ставит следующий (хук говорит, на какое время), после N-го — тишина. Причина: VS Code показывает каждый
отклонённый хуком тик строкой «UserPromptSubmit operation blocked by hook» — при прежнем тике раз в 10 минут это
~6 строк в час во время работы и десятки за вечер после последнего пинга (жалоба Евгения 14.12.2026).
Хук ничего не отклоняет: тик раньше срока (ты писал после постановки таймера, кэш тёплый) пропускается к модели с
указанием переставить таймер; твоё сообщение сбрасывает счёт пингов и, если цепочка оборвалась, просит поставить
таймер заново (один вызов CronCreate при возвращении).
Старая схема (с 19.11.2026, без поля `chain`): повторяющийся тик раз в 10 минут, хук отклоняет лишние тики —
понимается как раньше, пока сессию не перезапустят /warm.

Режим «на день» (с 15.12.2026, `plan day [ЧЧ:ММ]`): пинги без лимита по числу, пока сессия простаивает, до ЧЧ:ММ
(по умолчанию 20:00, можно до 24:00); после этого часа таймер не ставится. Никогда не пингует с 01:00 до 05:00:
ночной пинг открыл бы новое пятичасовое окно и сбил сетку окон 05/10/15/20 (облачная задача «Старт 5-часового окна»).
Время дня отсчитывается от последнего обращения: работа в 00:30 относится к прошедшему дню. Его же включает /handoff-query.

Команды:
  plan [N]  — записать состояние (N пингов после каждой паузы, по умолчанию 5, максимум 8), напечатать
              `once <выражение>` для первого разового таймера и `cold ЧЧ:ММ` (когда остынет кэш, если уйти сейчас);
  plan day [ЧЧ:ММ] — режим «на день» (см. выше); если час уже прошёл — печатает `off` и состояние не пишет;
  clear     — убрать состояние; печатает «WARM: был активен» или «WARM: не было»;
  hook      — для UserPromptSubmit (читает JSON со стандартного ввода).

Старое состояние (фиксированные пинги до 19.11: поля `until`, `pings`) понимается как раньше:
только строка «warm до» в шапке, пинги не блокируются.
Рубильник: удалить хук `warm_state.py hook` из ~/.claude/settings.json и команду /warm.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
from pathlib import Path
from typing import Any

STATE_DIR = Path(os.environ.get("WARM_STATE_DIR") or Path.home() / ".claude" / "warm")
INTERVAL_MIN = 45   # старая схема: расчётный шаг пингов для «warm до» (тик раз в 10 мин, пинг через 38–48 мин)
DUE_MIN = 38        # старая схема: пинг нужен, если с последнего обращения к модели прошло не меньше
CHAIN_STEP_MIN = 55  # цепочка: следующий разовый таймер через 55 мин (по минуту вниз — 54–55 мин); кэш живёт 60 (просьба Евгения 14.12)
CHAIN_DUE_MIN = 50   # цепочка: тик считается пингом, если с последнего обращения к модели прошло не меньше
TICK_TEXT = "Пинг прогрева кэша: тик. Без указания хука — одна строка «тик» с шапкой."
CACHE_TTL_MIN = 60
DEFAULT_PINGS = 5
MAX_PINGS = 8
TICK_CRON = "*/10 * * * *"
TICK_PREFIX = "Пинг прогрева кэша"
DAY_DEFAULT = "20:00"   # режим «на день»: до скольки греть по умолчанию (решение Евгения 15.12.2026)
NIGHT_FROM, NIGHT_TO = 1, 5  # с 01:00 до 05:00 пингов нет: иначе откроется ночное окно и собьётся сетка 05/10/15/20


def now() -> float:
    """Текущее время в секундах; для тестов подменяется WARM_FAKE_NOW."""
    fake = os.environ.get("WARM_FAKE_NOW")
    return float(fake) if fake else dt.datetime.now().timestamp()


def hhmm(ts: float) -> str:
    """Время ЧЧ:ММ по местным часам."""
    return dt.datetime.fromtimestamp(ts).strftime("%H:%M")


def state_file(sid: str | None = None) -> Path | None:
    """Файл состояния сессии или None, если сессия неизвестна."""
    sid = sid or os.environ.get("CLAUDE_CODE_SESSION_ID")
    return STATE_DIR / f"{sid}.json" if sid else None


def load(f: Path) -> dict[str, Any] | None:
    """Читает состояние; None, если файла нет или он битый."""
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def save(f: Path, data: dict[str, Any]) -> None:
    """Атомарная запись состояния."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    tmp.replace(f)


def is_sliding(st: dict[str, Any]) -> bool:
    """Состояние новой (скользящей) схемы."""
    return "last_activity" in st and "n" in st


def base_time(st: dict[str, Any]) -> float:
    """Время последнего обращения к модели: сообщение или пинг."""
    return max(float(st.get("last_activity", 0)), float(st.get("last_ping", 0)))


def step_min(st: dict[str, Any]) -> int:
    """Шаг пингов: 55 мин в цепочке, 45 в старой схеме."""
    return CHAIN_STEP_MIN if st.get("chain") else INTERVAL_MIN


def day_end(st: dict[str, Any], t: float) -> float:
    """Режим «на день»: до какого момента греть, считая день от времени t (ночь до 05:00 — прошедший день)."""
    hh, mm = (int(x) for x in str(st.get("day", DAY_DEFAULT)).split(":"))
    d = dt.datetime.fromtimestamp(t)
    if d.hour < NIGHT_TO:
        d -= dt.timedelta(days=1)
    base = d.replace(hour=0, minute=0, second=0, microsecond=0)
    return (base + dt.timedelta(hours=hh, minutes=mm)).timestamp()


def night(t: float) -> bool:
    """Время в ночном промежутке 01:00–05:00, когда пинговать нельзя."""
    return NIGHT_FROM <= dt.datetime.fromtimestamp(t).hour < NIGHT_TO


def may_ping_at(st: dict[str, Any], at: float, ref: float) -> bool:
    """Режим «на день»: разрешён ли пинг в момент at (до конца дня, отсчитанного от ref, и не ночью)."""
    return at < day_end(st, ref) and not night(at)


def cold_time(st: dict[str, Any]) -> float:
    """Когда остынет кэш, если больше ничего не придёт и оставшиеся пинги дойдут."""
    if st.get("day"):
        b = base_time(st)
        last, step = b, CHAIN_STEP_MIN * 60
        while may_ping_at(st, last + step, b):
            last += step
        return last + CACHE_TTL_MIN * 60
    left = max(0, int(st["n"]) - int(st.get("done", 0)))
    return base_time(st) + left * step_min(st) * 60 + CACHE_TTL_MIN * 60


def once_at(t: float) -> tuple[float, str]:
    """Время следующего разового таймера (t + 55 мин, по минуту вниз) и cron-выражение для CronCreate."""
    d = dt.datetime.fromtimestamp(t + CHAIN_STEP_MIN * 60).replace(second=0, microsecond=0)
    return d.timestamp(), f"{d.minute} {d.hour} {d.day} {d.month} *"


def arm_text(t: float, tick: bool = True) -> tuple[float, str]:
    """Указание модели поставить следующий разовый таймер; возвращает его время. tick — ответ на тик (без лишнего)."""
    at, cron = once_at(t)
    text = (f"Поставь следующий разовый таймер прогрева: CronCreate с cron «{cron}», recurring: false, текст "
            f"«{TICK_TEXT}» (схема не загружена — сначала ToolSearch select:CronCreate).")
    return at, text + (" Других инструментов не вызывай." if tick else "")


def cmd_plan_day(arg: str | None) -> None:
    """Режим «на день»: пинги без лимита по числу до ЧЧ:ММ."""
    hhmm_arg = (arg or DAY_DEFAULT).strip()
    try:
        hh, mm = (int(x) for x in hhmm_arg.split(":"))
        if not (6 <= hh <= 24 and 0 <= mm < 60) or (hh == 24 and mm):
            raise ValueError
    except ValueError:
        print(f"NOTE время «{hhmm_arg}» не понято (нужно ЧЧ:ММ от 06:00 до 24:00) — ставлю {DAY_DEFAULT}")
        hh, mm = (int(x) for x in DAY_DEFAULT.split(":"))
    t = now()
    st = {"n": 10**6, "done": 0, "last_activity": t, "last_ping": 0.0, "started": t, "chain": True,
          "day": f"{hh:02d}:{mm:02d}", "next_at": 0.0}
    at, cron = once_at(t)
    f = state_file()
    if not may_ping_at(st, at, t):
        if f:
            f.unlink(missing_ok=True)
        print(f"off уже позже {st['day']} или ночь — прогрев не включаю")
        return
    st["next_at"] = at
    if f:
        save(f, st)
    print(f"once {cron}")
    print(f"day до {st['day']}")
    print(f"cold {hhmm(cold_time(st))}")


def cmd_plan(arg: str | None) -> None:
    """Записывает состояние и печатает данные для таймера."""
    if arg and arg.strip().lower().startswith("day"):
        rest = arg.strip()[3:].strip()
        cmd_plan_day(rest or None)
        return
    try:
        n = int(float(arg)) if arg else DEFAULT_PINGS
    except ValueError:
        n = DEFAULT_PINGS
        print("NOTE аргумент не понят — ставлю 5 пингов")
    if n > MAX_PINGS:
        print(f"NOTE больше {MAX_PINGS} пингов не ставлю: прогрев дольше ~8 ч не окупается")
    n = max(1, min(MAX_PINGS, n))
    t = now()
    at, cron = once_at(t)
    st = {"n": n, "done": 0, "last_activity": t, "last_ping": 0.0, "started": t, "chain": True, "next_at": at}
    f = state_file()
    if f:
        save(f, st)
    print(f"once {cron}")
    print(f"pings {n}")
    print(f"cold {hhmm(cold_time(st))}")


def cmd_clear() -> None:
    """Убирает состояние и говорит, был ли прогрев активен."""
    f = state_file()
    if not f or not f.exists():
        print("WARM: не было")
        return
    st = load(f) or {}
    f.unlink(missing_ok=True)
    if is_sliding(st):
        print("WARM: был активен — сними таймер")
    elif float(st.get("until", 0)) > now():
        print("WARM: был активен — сними пинги")
    else:
        print("WARM: не было (истёк)")


def emit(context: str | None = None, block: str | None = None) -> None:
    """Печатает ответ хука: блокировка или дополнительный контекст."""
    if block is not None:
        print(json.dumps({"decision": "block", "reason": block}, ensure_ascii=False))
    elif context:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                                 "additionalContext": context}}, ensure_ascii=False))


def header_hint(until: float) -> str:
    """Подсказка для шапки ответа."""
    return f"Прогрев кэша идёт: допиши в конец ПЕРВОЙ строки шапки « · warm до {hhmm(until)}» (как есть, без пересказа)."


def handle_legacy(st: dict[str, Any]) -> None:
    """Старые фиксированные пинги: только строка для шапки."""
    until = float(st.get("until", 0))
    f = state_file()
    if until <= now():
        if f:
            f.unlink(missing_ok=True)
        return
    emit(context=header_hint(until))


def handle_tick(f: Path, st: dict[str, Any]) -> None:
    """Сообщение таймера: пропустить к модели (пинг) или отклонить бесплатно."""
    t = now()
    n, done = int(st["n"]), int(st.get("done", 0))
    if done >= n or t - base_time(st) < DUE_MIN * 60:
        emit(block="пинг не нужен")
        return
    st["done"], st["last_ping"] = done + 1, t
    save(f, st)
    k = done + 1
    cold = hhmm(cold_time(st))
    text = f"Это пинг прогрева кэша {k}/{n}. Ответь ОДНОЙ строкой: шапка и слова «прогрев {k}/{n}». Ничего не запускай и не проверяй."
    if k == n:
        text += f" Это последний пинг: добавь «кэш остынет в {cold}»."
    emit(context=text + " " + header_hint(cold_time(st)))


def handle_chain_tick(f: Path, st: dict[str, Any]) -> None:
    """Цепочка: разовый таймер сработал. Ничего не отклоняем — отклонение видно в VS Code строкой «blocked»."""
    t = now()
    if st.get("day"):
        handle_day_tick(f, st, t)
        return
    n, done = int(st["n"]), int(st.get("done", 0))
    if done >= n:
        st["next_at"] = 0.0
        save(f, st)
        emit(context="Это лишний тик прогрева: все пинги сделаны. Ответь ОДНОЙ строкой: шапка и «прогрев завершён». "
                     "Таймер не ставь, ничего не запускай.")
        return
    if t - base_time(st) < CHAIN_DUE_MIN * 60:
        # Ты писал после постановки таймера — кэш тёплый, пинг не нужен: только переставить таймер на +55 от сообщения.
        at, arm = arm_text(base_time(st))
        st["next_at"] = at
        save(f, st)
        emit(context=f"Это тик прогрева раньше срока (кэш тёплый). {arm} Затем ответь ОДНОЙ строкой: шапка и "
                     f"«таймер прогрева на {hhmm(at)}». " + header_hint(cold_time(st)))
        return
    k = done + 1
    st["done"], st["last_ping"] = k, t
    text = f"Это пинг прогрева кэша {k}/{n}."
    if k < n:
        at, arm = arm_text(t)
        st["next_at"] = at
        text += f" {arm} Затем ответь ОДНОЙ строкой: шапка и слова «прогрев {k}/{n}»."
    else:
        st["next_at"] = 0.0
        text += (f" Это последний пинг: таймер НЕ ставь. Ответь ОДНОЙ строкой: шапка и слова «прогрев {k}/{n}, "
                 f"кэш остынет в {hhmm(cold_time(st))}». Ничего не запускай.")
    save(f, st)
    emit(context=text + " " + header_hint(cold_time(st)))


def handle_day_tick(f: Path, st: dict[str, Any], t: float) -> None:
    """Режим «на день»: тик таймера — пинг и следующий таймер, пока не наступил конец дня."""
    if not may_ping_at(st, t, base_time(st)):
        st["next_at"] = 0.0
        save(f, st)
        emit(context=f"Это тик прогрева после {st['day']} (или ночью): прогрев на сегодня закончен. Ответь ОДНОЙ "
                     "строкой: шапка и «прогрев на сегодня закончен». Таймер не ставь, ничего не запускай.")
        return
    if t - base_time(st) < CHAIN_DUE_MIN * 60:
        at, arm = arm_text(base_time(st))
        st["next_at"] = at
        save(f, st)
        emit(context=f"Это тик прогрева раньше срока (кэш тёплый). {arm} Затем ответь ОДНОЙ строкой: шапка и "
                     f"«таймер прогрева на {hhmm(at)}». " + header_hint(cold_time(st)))
        return
    k = int(st.get("done", 0)) + 1
    st["done"], st["last_ping"] = k, t
    at, _cron = once_at(t)
    text = f"Это пинг прогрева кэша {k} (режим до {st['day']})."
    if may_ping_at(st, at, t):
        at, arm = arm_text(t)
        st["next_at"] = at
        text += f" {arm} Затем ответь ОДНОЙ строкой: шапка и слова «прогрев {k}, до {st['day']}»."
    else:
        st["next_at"] = 0.0
        text += (f" Это последний пинг на сегодня: таймер НЕ ставь. Ответь ОДНОЙ строкой: шапка и слова «прогрев {k}, "
                 f"кэш остынет в {hhmm(cold_time(st))}». Ничего не запускай.")
    save(f, st)
    emit(context=text + " " + header_hint(cold_time(st)))


def handle_activity(f: Path, st: dict[str, Any]) -> None:
    """Любое другое сообщение (обращение к модели): сбросить счёт пингов, показать «warm до».

    Цепочка: если таймера впереди нет (оборвалась после последнего пинга или не поставлен), попросить поставить заново.
    """
    t = now()
    st["done"], st["last_activity"], st["last_ping"] = 0, t, 0.0
    extra = ""
    day_ok = not st.get("day") or may_ping_at(st, once_at(t)[0], t)
    if st.get("chain") and float(st.get("next_at", 0)) <= t and day_ok:
        at, arm = arm_text(t, tick=False)
        st["next_at"] = at
        extra = f"Отдельно, НЕ для шапки и не для ответа по сути: прогрев кэша на паузе. {arm} Сделай это одним вызовом в начале ответа и не упоминай. "
    save(f, st)
    emit(context=extra + header_hint(cold_time(st)))


def cmd_hook() -> None:
    """Хук UserPromptSubmit. Любая ошибка — молча (хук не должен мешать сообщению)."""
    try:
        try:
            inp = json.loads(sys.stdin.read() or "{}")
        except ValueError:
            inp = {}
        prompt = str(inp.get("prompt", "")).lstrip()
        is_tick = prompt.startswith(TICK_PREFIX)
        sid = inp.get("session_id") or os.environ.get("CLAUDE_CODE_SESSION_ID")
        f = state_file(sid)
        st = load(f) if f and f.exists() else None
        if st is None:
            if is_tick:
                emit(block="таймер без состояния")
            return
        if not is_sliding(st):
            handle_legacy(st)
        elif is_tick:
            (handle_chain_tick if st.get("chain") else handle_tick)(f, st)
        else:
            handle_activity(f, st)
    except Exception:
        return


def main() -> None:
    """Точка входа."""
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "plan":
        cmd_plan(sys.argv[2] if len(sys.argv) > 2 else None)
    elif cmd == "clear":
        cmd_clear()
    elif cmd == "hook":
        cmd_hook()
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
