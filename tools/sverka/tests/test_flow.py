"""Сквозные проверки на временных репозиториях: выгрузка и патчи, публикация ветки, модель-подделка, ночь целиком."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from helpers import PARCELO_CFG, commit, make_ctx, make_repo, sh

import ghops
import model
import sverka
import workspace
from common import read_state


class Workspace(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = make_repo(self.root / "scratch", "p", {"wiki/a.md": "a\n", "src/x.js": "1\n"})
        self.ctx = make_ctx(self.root / "base", self.root / "scratch")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_export_collect_publish(self) -> None:
        folder = workspace.export_tree(self.ctx, self.repo, "origin/main", "m-p")
        self.assertFalse((folder / ".git").exists())
        self.assertEqual((folder / "wiki/a.md").read_text(), "a\n")
        (folder / "wiki/a.md").write_text("b\n")
        (folder / "test/newText.test.mjs").parent.mkdir()
        (folder / "test/newText.test.mjs").write_text("t\n")
        (folder / ".sverka").mkdir()
        (folder / ".sverka/x.diff").write_text("d")
        patches = workspace.collect_patches(self.ctx, self.repo, "origin/main", folder)
        self.assertEqual(sorted(patches), ["test/newText.test.mjs", "wiki/a.md"])
        workspace.drop_export(self.ctx, folder)
        self.assertFalse(folder.exists())
        branch = workspace.publish_branch(self.ctx, self.repo, "origin/main", "sverka/p-x",
                                          [patches["wiki/a.md"]], "docs: x")
        self.assertEqual(branch, "sverka/p-x")
        self.assertIn("sverka/p-x", sh(self.repo, "ls-remote", "--heads", "origin"))
        self.assertEqual(sh(self.repo, "worktree", "list").count("\n"), 0)       # временная копия убрана
        self.assertEqual(sh(self.repo, "branch", "--list", "sverka/p-x"), "")      # локальная ветка убрана
        again = workspace.publish_branch(self.ctx, self.repo, "origin/main", "sverka/p-x",
                                         [patches["wiki/a.md"]], "docs: x")
        self.assertEqual(again, "sverka/p-x-2")

    def test_safe_rmtree_refuses_outside(self) -> None:
        with self.assertRaises(RuntimeError):
            workspace.safe_rmtree(self.ctx, self.root / "scratch")


class FakeModelAndGh(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ctx = make_ctx(self.root / "base", self.root / "scratch")
        self.log = self.root / "gh.log"
        os.environ["FAKE_GH_LOG"] = str(self.log)
        for k in ("FAKE_CLAUDE_EDITS", "FAKE_CLAUDE_RESULT", "FAKE_CLAUDE_MCP", "FAKE_GH_VIEW"):
            os.environ.pop(k, None)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_model_ok_and_isolation_breach(self) -> None:
        folder = self.root / "f"
        folder.mkdir()
        os.environ["FAKE_CLAUDE_RESULT"] = '{"internal": [], "cards": []}'
        res = model.run_model(self.ctx, folder, "промпт", self.root / "log/p.jsonl")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["cost_usd"], 0.12)
        os.environ["FAKE_CLAUDE_MCP"] = '[{"name": "claude.ai Gmail"}]'
        res = model.run_model(self.ctx, folder, "промпт", self.root / "log/p2.jsonl")
        self.assertFalse(res["ok"])
        self.assertIn("изоляция", res["error"])

    def test_wait_and_merge(self) -> None:
        repo = make_repo(self.root / "scratch", "p", {"a": "x"})
        self.assertEqual(ghops.wait_and_merge(self.ctx, repo, 5, ci=False, sleep_s=0), "merged")
        os.environ["FAKE_GH_VIEW"] = json.dumps({"state": "OPEN", "mergeable": "CONFLICTING", "statusCheckRollup": []})
        self.assertEqual(ghops.wait_and_merge(self.ctx, repo, 5, ci=True, sleep_s=0), "conflict")
        os.environ["FAKE_GH_VIEW"] = json.dumps({"state": "OPEN", "mergeable": "MERGEABLE",
                                                 "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "FAILURE"}]})
        self.assertEqual(ghops.wait_and_merge(self.ctx, repo, 5, ci=True, sleep_s=0), "ci_failed")


class Night(unittest.TestCase):
    """Ночь целиком: правка вики (влить) и карточка ответа клиенту (черновик PR); dry — без публикаций."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.scratch = self.root / "scratch"
        self.repo = make_repo(self.scratch, "parcelo", {
            ".sverka.json": json.dumps(PARCELO_CFG), "wiki/price.md": "Наценка 10 %.\n",
            "docs/client-answers/price.md": "Цена от 10 €.\n", "src/services/pricing/calc.js": "const P = 10;\n"})
        self.base_sha = sh(self.repo, "rev-parse", "HEAD")
        commit(self.repo, {"src/services/pricing/calc.js": "const P = 12;\n"}, "feat: цена 12", push=True)
        self.log = self.root / "gh.log"
        os.environ["FAKE_GH_LOG"] = str(self.log)
        os.environ.pop("FAKE_GH_VIEW", None)
        os.environ.pop("FAKE_CLAUDE_MCP", None)
        os.environ["FAKE_CLAUDE_EDITS"] = json.dumps({"wiki/price.md": "Наценка 12 %.\n",
                                                      "docs/client-answers/price.md": "Цена от 12 €.\n"})
        os.environ["FAKE_CLAUDE_RESULT"] = json.dumps({
            "internal": [{"file": "wiki/price.md", "changed": True, "why": "P=12"}],
            "cards": [{"file": "docs/client-answers/price.md", "group": "answers", "before": "Цена от 10 €.",
                       "after": "Цена от 12 €.", "commit": "abc", "why": "цена в коде 12", "test_file": None,
                       "test_note": "нет теста"}], "notes": []})

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def night(self, mode: str, *flags: str) -> None:
        base = self.root / "base"
        make_ctx(base, self.scratch, {"mode": mode})
        state = {"projects": {"parcelo": {"last_head": self.base_sha}}}
        (base / "state.json").write_text(json.dumps(state))
        sverka.main(["run", "--base", str(base), "--only", "parcelo", "--no-cleanup", *flags])

    def calls(self):
        return [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_live(self) -> None:
        self.night("live")
        calls = self.calls()
        creates = [c for c in calls if c[:2] == ["pr", "create"]]
        self.assertEqual(len(creates), 2)
        self.assertNotIn("--draft", creates[0])           # внутреннее — обычный PR
        self.assertIn("--draft", creates[1])              # карточка — черновик
        self.assertTrue(any(c[:2] == ["pr", "merge"] for c in calls))
        state = read_state(make_ctx(self.root / "base", self.scratch, {"mode": "live"}))
        card = next(iter(state["cards"].values()))
        self.assertEqual((card["status"], card["group"]), ("open", "answers"))
        self.assertEqual(state["projects"]["parcelo"]["last_head"], sh(self.repo, "rev-parse", "origin/main"))
        heads = sh(self.repo, "ls-remote", "--heads", "origin")
        self.assertIn("sverka/parcelo-answers-", heads)
        report = next((self.root / "base/reports").glob("*.md")).read_text()
        self.assertIn("влито PR 1", report)

    def test_dry(self) -> None:
        self.night("dry")
        self.assertFalse(any(c[:2] == ["pr", "create"] for c in self.calls()))
        state = read_state(make_ctx(self.root / "base", self.scratch))
        self.assertEqual(state["cards"], {})
        self.assertEqual(state["projects"]["parcelo"]["last_head"], self.base_sha)   # dry не сдвигает отсчёт
        report = next((self.root / "base/reports").glob("*.md")).read_text()
        self.assertIn("поправила бы внутренние: wiki/price.md", report)
        self.assertIn("dry: карточка не создана", report)

    def test_forbidden_file_blocks_publish(self) -> None:
        os.environ["FAKE_CLAUDE_EDITS"] = json.dumps({"src/services/pricing/calc.js": "hack"})
        self.night("live")
        self.assertFalse(any(c[:2] == ["pr", "create"] for c in self.calls()))
        report = next((self.root / "base/reports").glob("*.md")).read_text()
        self.assertIn("публикация запрещена", report)

    def test_off_switch(self) -> None:
        base = self.root / "base"
        make_ctx(base, self.scratch, {"mode": "live"})
        (base / "OFF").write_text("")
        self.assertEqual(sverka.main(["run", "--base", str(base), "--only", "parcelo"]), 0)
        self.assertFalse((base / "reports").exists())



class Page(unittest.TestCase):
    """Страница карточек: защита от чужих запросов, «нет» закрывает PR, «да» вливает в фоне."""

    def setUp(self) -> None:
        import threading
        from http.server import ThreadingHTTPServer
        import page
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        repo = make_repo(self.root / "scratch", "p", {"a": "x"})
        self.ctx = make_ctx(self.root / "base", self.root / "scratch")
        os.environ["FAKE_GH_LOG"] = str(self.root / "gh.log")
        os.environ.pop("FAKE_GH_VIEW", None)
        card = {"project": "p", "repo": str(repo), "group": "answers", "file": "f.md", "before": "b", "after": "a",
                "commit": "abc", "why": "w", "test_file": None, "test_note": "", "fp": "fp1", "pr": 7,
                "url": "https://github.com/o/r/pull/7", "branch": "sverka/x", "status": "open",
                "created": "2026-12-14T02:20:00+00:00", "ci": False}
        state = {"cards": {"c1": dict(card, id="c1"), "c2": dict(card, id="c2", fp="fp2", pr=8)}}
        (self.root / "base/state.json").write_text(json.dumps(state))
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), page.make_handler(self.ctx))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}"

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def post(self, body: dict, ctype: str = "application/json") -> int:
        import urllib.error
        import urllib.request
        req = urllib.request.Request(self.url + "/api/answer", data=json.dumps(body).encode(),
                                     headers={"Content-Type": ctype}, method="POST")
        try:
            return urllib.request.urlopen(req).status
        except urllib.error.HTTPError as exc:
            return exc.code

    def test_answers(self) -> None:
        import time
        import urllib.request
        self.assertEqual(urllib.request.urlopen(self.url + "/").status, 200)
        self.assertEqual(self.post({"id": "c1", "answer": "no"}, "text/plain"), 403)
        self.assertEqual(self.post({"id": "c1", "answer": "no"}), 200)
        state = read_state(self.ctx)
        self.assertEqual(state["cards"]["c1"]["status"], "rejected")
        self.assertEqual(state["rejected"], ["fp1"])
        self.assertEqual(self.post({"id": "c2", "answer": "yes"}), 200)
        for _ in range(50):
            if read_state(self.ctx)["cards"]["c2"]["status"] == "merged":
                break
            time.sleep(0.1)
        self.assertEqual(read_state(self.ctx)["cards"]["c2"]["status"], "merged")
        log = (self.root / "gh.log").read_text()
        self.assertIn('"close", "7"', log)
        self.assertIn('"ready", "8"', log)
        self.assertIn('"merge", "8"', log)

    def test_conflict_returns_to_queue(self) -> None:
        import time
        os.environ["FAKE_GH_VIEW"] = json.dumps({"state": "OPEN", "mergeable": "CONFLICTING", "statusCheckRollup": []})
        self.assertEqual(self.post({"id": "c2", "answer": "yes"}), 200)
        for _ in range(50):
            if read_state(self.ctx)["cards"]["c2"]["status"] == "expired":
                break
            time.sleep(0.1)
        state = read_state(self.ctx)
        self.assertEqual(state["cards"]["c2"]["status"], "expired")
        self.assertEqual(state["revisit"]["p"][0]["reason"], "конфликт с main")
        self.assertIn('"close", "8"', (self.root / "gh.log").read_text())

    def test_foreign_origin_refused(self) -> None:
        import urllib.error
        import urllib.request
        req = urllib.request.Request(self.url + "/api/answer", data=b'{"id": "c1", "answer": "no"}', method="POST",
                                     headers={"Content-Type": "application/json", "Origin": "http://evil.example"})
        with self.assertRaises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(req)
        self.assertEqual(err.exception.code, 403)


class Scheduled(unittest.TestCase):
    """Запуск launchd во вторник и среду: повтор, только если на этой неделе модель ещё не отработала."""

    def test_tuesday_skips_when_week_done(self) -> None:
        import datetime as dt
        with tempfile.TemporaryDirectory() as t:
            base = Path(t) / "base"
            make_ctx(base, Path(t) / "scratch", {"mode": "dry"})

            class Tuesday(dt.datetime):
                @classmethod
                def now(cls, tz=None):
                    return cls(2026, 12, 15, 3, 17)

            real = sverka.datetime
            sverka.datetime = Tuesday
            try:
                (base / "state.json").write_text(json.dumps({"model_week": sverka.week_id()}))
                self.assertEqual(sverka.main(["run", "--base", str(base), "--scheduled", "--only", "x"]), 0)
                self.assertFalse((base / "reports").exists())          # повтор не нужен — ничего не делали
                (base / "state.json").write_text(json.dumps({"model_week": "2026-W01"}))
                sverka.main(["run", "--base", str(base), "--scheduled", "--only", "x", "--no-cleanup"])
                self.assertTrue((base / "reports").exists())           # неделя не засчитана — сверка идёт
            finally:
                sverka.datetime = real


if __name__ == "__main__":
    unittest.main()
