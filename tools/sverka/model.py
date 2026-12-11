"""Запуск модели на проект: `claude -p` в изоляции, проверка по событию init, разбор итогового JSON.

Флаги проверены пробными запусками 11.12.2026 (план, раздел 0): --restricted держит файловые инструменты в
рабочей папке, --permission-mode dontAsk отказывает во всём, что не разрешено, без вопроса. Bash модели не дан:
правило Bash(git log *) пропустило `git log --output=../leak.txt` — запись вне папки.
"""
from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from common import BASE, Ctx, child_env

TOOLS = ["Read", "Edit", "Write", "Grep", "Glob"]
RULES = {
    "parcelo-bez-perevozchika": "Parcelo: в текстах для клиентов курьерскую компанию не называть (Correos, GLS, SEUR и т.п.) — только «курьер» (решение Евгения 12.11.2026).",
    "vega-bez-kurerov": "Vega: «курьеров» нет. Сотрудники, выезжающие к клиенту, — менеджеры; операторы принимают заявки; служба заботы — Ирина.",
    "roman-na-vy": "К Роману (владелец Vega) — на «вы» со строчной буквы: вы, вас, вам, ваш.",
}


def build_cmd(ctx: Ctx) -> List[str]:
    """Команда claude -p; промпт идёт через stdin (--allowedTools забирает все следующие слова)."""
    return [ctx.cfg["claude_bin"], "-p", "--model", ctx.cfg["model"],
            "--output-format", "stream-json", "--verbose", "--no-session-persistence",
            "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
            "--restricted", "--tools", ",".join(TOOLS),
            "--allowedTools", *TOOLS, "--permission-mode", "dontAsk"]


def build_prompt(project: str, ref: str, digest: str, rules: List[str], test_globs: List[str],
                 rejected: List[Dict[str, str]], revisit: List[Dict[str, Any]],
                 waiting: Optional[List[Dict[str, Any]]] = None) -> str:
    """Подставляет выжимку и правила в prompt.md."""
    text = (BASE / "prompt.md").read_text(encoding="utf-8")
    rules_text = "\n".join(f"- {RULES[r]}" for r in rules if r in RULES) or "- особых правил нет"
    rej = "\n".join(f"- {r['file']}: «{r['before'][:120]}» → «{r['after'][:120]}»" for r in rejected) or "- нет"
    rev = "\n".join(f"- {c['file']} ({c.get('reason', '')}): было «{c['before'][:200]}», предлагалось «{c['after'][:200]}»"
                    + (f"; комментарий Евгения: {c['comment']}" if c.get("comment") else "") for c in revisit) or "- нет"
    wait = "\n".join(f"- {c['file']}: «{c['before'][:120]}» → «{c['after'][:120]}»" for c in waiting or []) or "- нет"
    for key, val in (("{{PROJECT}}", project), ("{{REF}}", ref), ("{{RULES}}", rules_text), ("{{WAITING}}", wait),
                     ("{{REJECTED}}", rej), ("{{REVISIT}}", rev), ("{{DIGEST}}", digest),
                     ("{{TEST_GLOBS}}", ", ".join(test_globs) or "тестов в этом проекте не кладём")):
        text = text.replace(key, val)
    return text


def check_init(event: Dict[str, Any]) -> Optional[str]:
    """Событие init: нет MCP-серверов, только разрешённые инструменты, режим dontAsk. Нарушение — текст ошибки."""
    if event.get("mcp_servers"):
        return "в сессии модели есть MCP-серверы: " + ", ".join(str(s.get("name", s)) for s in event["mcp_servers"])
    if not isinstance(event.get("tools"), list):
        return "в событии init нет списка инструментов"
    extra = sorted(set(event["tools"]) - set(TOOLS))
    if extra:
        return "лишние инструменты у модели: " + ", ".join(extra)
    if event.get("permissionMode") != "dontAsk":
        return f"режим разрешений {event.get('permissionMode')!r} вместо dontAsk"
    return None


def parse_answer(text: str) -> Dict[str, Any]:
    """JSON из последнего сообщения модели (допускает обёртку ```json); не JSON — ValueError."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError("в ответе модели нет JSON")
    data = json.loads(text[start:end + 1])
    data.setdefault("internal", [])
    data.setdefault("cards", [])
    data.setdefault("notes", [])
    return data


def run_model(ctx: Ctx, folder: Path, prompt: str, log_path: Path) -> Dict[str, Any]:
    """Запускает модель в folder, пишет stream-json в log_path. Возвращает итог запуска (без исключений)."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    out: Dict[str, Any] = {"ok": False, "error": None, "text": "", "cost_usd": 0.0, "usage": {},
                           "turns": 0, "denials": [], "timeout": False}
    with open(log_path, "w", encoding="utf-8") as log, open(log_path.with_suffix(".err"), "w") as err:
        try:
            proc = subprocess.Popen(build_cmd(ctx), cwd=str(folder), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=err, text=True, env=child_env())
        except OSError as exc:
            out["error"] = f"claude не запустился: {exc}"
            return out
        timer = threading.Timer(int(ctx.cfg["timeout_min"]) * 60, lambda: (out.update(timeout=True), proc.kill()))
        timer.start()
        try:
            assert proc.stdin and proc.stdout
            try:
                proc.stdin.write(prompt)
                proc.stdin.close()
            except BrokenPipeError:
                pass  # claude вышел раньше — причина будет в журнале и .err
            init_ok = False
            for line in proc.stdout:
                log.write(line)
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if ev.get("type") == "system" and ev.get("subtype") == "init":
                    bad = check_init(ev)
                    if bad:
                        out["error"] = "изоляция не подтвердилась: " + bad
                        proc.kill()
                        break
                    init_ok = True
                elif not init_ok and ev.get("type") in ("assistant", "user", "result"):
                    out["error"] = "изоляция не подтверждена: модель начала работу без события init (формат claude изменился?)"
                    proc.kill()
                    break
                elif ev.get("type") == "result":
                    out.update(text=ev.get("result") or "", cost_usd=ev.get("total_cost_usd") or 0.0,
                               usage=ev.get("usage") or {}, turns=ev.get("num_turns") or 0,
                               denials=ev.get("permission_denials") or [])
                    if ev.get("is_error"):
                        out["error"] = "модель завершилась ошибкой: " + str(ev.get("result"))[:300]
            proc.stdout.close()
            proc.wait()
        finally:
            timer.cancel()
    if out["timeout"]:
        out["error"] = f"таймаут {ctx.cfg['timeout_min']} мин"
    elif not out["error"] and not out["text"]:
        out["error"] = f"нет итога модели (код {proc.returncode}); журнал {log_path}"
    out["ok"] = out["error"] is None
    return out
