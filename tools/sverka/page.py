#!/usr/bin/env python3
"""Утренняя страница карточек сверки: http://127.0.0.1:8779/ (только этот адрес, стандартная библиотека).

launchd com.evgenij.sverka-page держит её запущенной. Ответ кнопкой сразу пишется в state.json;
«да» — черновик PR становится готовым и вливается после проверок (в фоне, статус виден на карточке).
Запуск руками: /usr/bin/python3 -I ~/.claude/tools/sverka/page.py [--port 8779] [--base ПАПКА]
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cards as cardlib  # noqa: E402
import ghops  # noqa: E402
from common import BASE, Ctx, load_ctx, read_state, state_lock  # noqa: E402

SHOWN = ("open", "merging", "merged", "rejected", "fix", "ci_failed")

PAGE = """<!doctype html><html lang="ru"><head><meta charset="utf-8"><title>Сверка — карточки</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
:root{--bg:#f6f5f1;--card:#fff;--ink:#1d1d1f;--mute:#6b6b70;--line:#deddd6;--ok:#1f7a4d;--no:#b3382c;--mid:#8a6d1a;--acc:#4a7dff}
@media (prefers-color-scheme:dark){:root{--bg:#17181a;--card:#222326;--ink:#ececec;--mute:#9a9aa0;--line:#35363a}}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 -apple-system,system-ui,sans-serif}
main{max-width:900px;margin:0 auto;padding:20px 16px 120px}h1{font-size:22px;margin:0 0 8px}
.bar{position:sticky;top:0;background:var(--bg);padding:10px 0;border-bottom:1px solid var(--line);display:flex;gap:14px;align-items:center;flex-wrap:wrap}
.c{background:var(--card);border:1px solid var(--line);border-left:5px solid var(--line);border-radius:10px;padding:14px 16px;margin:14px 0}
.c.cur{outline:2px solid var(--acc)}.c.merged{border-left-color:var(--ok)}.c.rejected{border-left-color:var(--no)}.c.fix,.c.merging{border-left-color:var(--mid)}
.lab{color:var(--mute);font-size:12px;text-transform:uppercase;letter-spacing:.04em;margin:10px 0 2px}
.t{white-space:pre-wrap;overflow-wrap:anywhere;padding:8px 10px;border-radius:8px;background:var(--bg)}
.meta{color:var(--mute);font-size:13px}button{font:inherit;padding:7px 14px;border-radius:7px;border:1px solid var(--line);background:transparent;color:inherit;cursor:pointer;margin:8px 6px 0 0}
input.note{width:100%;box-sizing:border-box;font:inherit;padding:6px 8px;margin-top:8px;border:1px solid var(--line);border-radius:6px;background:transparent;color:inherit}
a{color:var(--acc)}kbd{border:1px solid var(--line);border-radius:4px;padding:0 5px;font-size:12px}
</style></head><body><main>
<h1>Сверка документации — правки текстов для людей</h1>
<p class="meta">Каждая карточка — правка одного файла в черновике PR. <kbd>1</kbd> да — влить после проверок · <kbd>2</kbd> нет — закрыть и больше не предлагать · <kbd>3</kbd> поправлю — закрыть, комментарий уйдёт модели следующей ночью · <kbd>N</kbd> следующая без ответа · <kbd>↑</kbd><kbd>↓</kbd> по списку.</p>
<div class="bar"><b id="cnt"></b><label><input type="checkbox" id="only" checked> только без ответа</label></div>
<div id="list"></div></main><script>
let rows=[],cur=0;
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const ST={open:'ждёт ответа',merging:'вливается…',merged:'влито',rejected:'нет',fix:'поправлю',ci_failed:'проверки красные'};
async function load(){rows=await (await fetch('/api/cards')).json();paint()}
function vis(){return rows.filter(r=>!document.getElementById('only').checked||r.status==='open')}
function paint(){const v=vis();cur=Math.min(cur,Math.max(0,v.length-1));
 const keep={};document.querySelectorAll('.c').forEach(el=>{const n=el.querySelector('input.note');if(n&&n.value)keep[el.dataset.id]=n.value});
 document.getElementById('cnt').textContent=`отвечено ${rows.filter(r=>r.status!=='open').length} из ${rows.length}`;
 document.getElementById('list').innerHTML=v.map((r,i)=>{const commit=r.url?r.url.replace(/\\/pull\\/\\d+$/,'/commit/'+r.commit):'';
 return `<div class="c ${r.status} ${i===cur?'cur':''}" data-i="${i}" data-id="${esc(r.id)}">
 <div class="meta">${esc(r.project)} · ${esc(r.group)} · <b>${esc(r.file)}</b> · ${ST[r.status]||esc(r.status)} ${r.note?'· '+esc(r.note):''}</div>
 <div class="lab">Было</div><div class="t">${esc(r.before)}</div><div class="lab">Стало</div><div class="t">${esc(r.after)}</div>
 <div class="lab">Почему</div><div>${esc(r.why)} ${r.commit?`(<a href="${esc(commit)}" target="_blank">${esc(r.commit.slice(0,9))}</a>)`:''}</div>
 <div class="lab">Тест</div><div>${esc(r.test_file||'нет')} — ${esc(r.test_note)}</div>
 ${r.diff?`<details ${r.diff.split('\\n').length<80?'open':''}><summary class="lab">Весь дифф PR — что на самом деле изменится</summary><div class="t" style="font:12px/1.45 ui-monospace,Menlo,monospace">${esc(r.diff)}</div></details>`:''}
 <div class="meta"><a href="${esc(r.url)}" target="_blank">PR #${r.pr}</a></div>
 ${r.status==='open'?`<input class="note" placeholder="комментарий (для «поправлю» — обязательно)" value="${esc(r.comment)}">
 <button onclick="ans(${i},'yes')">1 да</button><button onclick="ans(${i},'no')">2 нет</button><button onclick="ans(${i},'fix')">3 поправлю</button>`:''}
 </div>`}).join('')||'<p>Карточек без ответа нет.</p>';
 document.querySelectorAll('.c').forEach(el=>{const n=el.querySelector('input.note');if(n&&keep[el.dataset.id])n.value=keep[el.dataset.id]});}
function typing(){const a=document.activeElement;return (a&&a.classList&&a.classList.contains('note'))||[...document.querySelectorAll('input.note')].some(n=>n.value.trim())}
async function ans(i,a){const r=vis()[i];const el=document.querySelector(`[data-i="${i}"] input.note`);const comment=el?el.value:'';
 if(a==='fix'&&!comment.trim()){alert('Для «поправлю» напиши, что поправить');return}
 const res=await (await fetch('/api/answer',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:r.id,answer:a,comment})})).json();
 if(res.error)alert(res.error);await load()}
document.addEventListener('keydown',e=>{if(e.target.tagName==='INPUT'&&e.key!=='Escape')return;const v=vis();
 if(e.key==='1')ans(cur,'yes');else if(e.key==='2')ans(cur,'no');else if(e.key==='3'){const el=document.querySelector(`[data-i="${cur}"] input.note`);if(el)el.focus()}
 else if(e.key==='n'||e.key==='N'){const k=v.findIndex((r,i)=>i>cur&&r.status==='open');cur=k<0?v.findIndex(r=>r.status==='open'):k;paint()}
 else if(e.key==='ArrowDown'){cur=Math.min(cur+1,v.length-1);paint()}else if(e.key==='ArrowUp'){cur=Math.max(cur-1,0);paint()}});
document.getElementById('only').onchange=paint;load();setInterval(()=>{if(!typing())load()},15000);
</script></body></html>"""


def list_cards(ctx: Ctx) -> List[Dict[str, Any]]:
    state = read_state(ctx)
    rows = [c for c in state["cards"].values() if c["status"] in SHOWN]
    return sorted(rows, key=lambda c: (c["status"] != "open", c["created"]))


def merge_in_background(ctx: Ctx, cid: str) -> None:
    """«да»: черновик → готов, ждать проверки, влить; красный CI — карточка снова «ждёт ответа» с пометкой."""
    card = read_state(ctx)["cards"][cid]
    repo = Path(card["repo"])
    ghops.gh(ctx, repo, "pr", "ready", str(card["pr"]))
    verdict = ghops.wait_and_merge(ctx, repo, int(card["pr"]), bool(card.get("ci")))
    if verdict == "merged":
        ghops.delete_remote_branch(repo, card["branch"])
    if verdict == "conflict":
        ghops.close(ctx, repo, int(card["pr"]), "Сверка: конфликт с main — правка вернётся следующей ночью")
    with state_lock(ctx) as state:
        c = state["cards"][cid]
        if verdict == "merged":
            c["status"] = "merged"
            c["note"] = "влито; Parcelo — дойдёт до людей со следующей выкаткой сервера" if "parcel" in c["project"] else "влито"
        elif verdict == "conflict":
            c["status"] = "expired"
            c["note"] = "конфликт с main — PR закрыт, правка вернётся следующей ночью"
            state["revisit"].setdefault(c["project"], []).append(cardlib.revisit_entry(c, "конфликт с main"))
        else:
            c["status"] = "open"
            c["note"] = f"не влито: {verdict} — посмотри PR"


def answer(ctx: Ctx, cid: str, ans: str, comment: str) -> Dict[str, Any]:
    with state_lock(ctx) as state:
        action = cardlib.apply_answer(state, cid, ans, comment)
        card = dict(state["cards"].get(cid) or {})
    if action == "none":
        return {"error": "карточка уже отвечена или не найдена"}
    if action == "ready-merge":
        threading.Thread(target=merge_in_background, args=(ctx, cid), daemon=True).start()
    elif action == "close":
        why = "нет" if ans == "no" else f"поправлю: {comment}"
        ghops.close(ctx, Path(card["repo"]), int(card["pr"]), f"Сверка: ответ Евгения — {why}")
    return {"ok": True}


def make_handler(ctx: Ctx):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _local(self) -> bool:
            """Защита от чужих страниц в браузере: Host только наш (DNS rebinding), тело — только JSON
            (Content-Type application/json вызывает предварительный запрос CORS, который сервер не пропускает)."""
            host = self.headers.get("Host", "")
            return host in (f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}")

        def do_GET(self) -> None:  # noqa: N802
            if not self._local():
                self._send(403, b"forbidden", "text/plain")
                return
            if self.path == "/":
                self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            elif self.path == "/api/cards":
                self._send(200, json.dumps(list_cards(ctx), ensure_ascii=False).encode("utf-8"), "application/json")
            else:
                self._send(404, b"not found", "text/plain")

        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/api/answer":
                self._send(404, b"not found", "text/plain")
                return
            if not self._local() or not self.headers.get("Content-Type", "").startswith("application/json"):
                self._send(403, b"forbidden", "text/plain")
                return
            origin = self.headers.get("Origin", "")
            if origin and origin not in (f"http://127.0.0.1:{self.server.server_port}", f"http://localhost:{self.server.server_port}"):
                self._send(403, b"forbidden", "text/plain")
                return
            try:
                data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
            except (ValueError, json.JSONDecodeError):
                self._send(400, b"bad json", "text/plain")
                return
            res = answer(ctx, str(data.get("id", "")), str(data.get("answer", "")), str(data.get("comment", "")))
            self._send(200, json.dumps(res, ensure_ascii=False).encode("utf-8"), "application/json")

        def log_message(self, *args: Any) -> None:
            pass

    return Handler


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int)
    ap.add_argument("--base", default=str(BASE))
    args = ap.parse_args()
    ctx = load_ctx(Path(args.base))
    port = args.port or int(ctx.cfg["port"])
    for cid, card in read_state(ctx)["cards"].items():  # «да» до перезапуска страницы — довливаем
        if card["status"] == "merging":
            threading.Thread(target=merge_in_background, args=(ctx, cid), daemon=True).start()
    ThreadingHTTPServer(("127.0.0.1", port), make_handler(ctx)).serve_forever()


if __name__ == "__main__":
    main()
