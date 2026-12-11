"""Чистые функции: настройки проекта, опись, карта кода, проверка правок, карточки, модель, gh, уборка.

Запуск: /usr/bin/python3 -I -m unittest discover -s ~/.claude/tools/sverka/tests -p 'test_*.py'
"""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from helpers import PARCELO_CFG, commit, make_repo, sh

import cards as cardlib
import cleanup
import ghops
import mechanics
import model
import validate
from common import now_utc
from inventory import main_repos, parse_log, survey
from projcfg import group_of, is_internal, load_project, origin_ref


class ProjectConfig(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_reads_from_origin_not_folder(self) -> None:
        repo = make_repo(self.root, "p", {"a.txt": "x", ".sverka.json": json.dumps({"mode": "live"})})
        (repo / ".sverka.json").write_text(json.dumps({"mode": "dry-local"}))
        cfg = load_project(repo, origin_ref(repo))
        self.assertEqual(cfg["mode"], "live")
        self.assertFalse(cfg["people"])  # по умолчанию тексты для людей не трогаем

    def test_missing_and_broken(self) -> None:
        repo = make_repo(self.root, "q", {"a.txt": "x"})
        self.assertIsNone(load_project(repo, "origin/main"))
        commit(repo, {".sverka.json": "{oops"}, "bad", push=True)
        with self.assertRaises(ValueError):
            load_project(repo, "origin/main")

    def test_groups(self) -> None:
        cfg = dict(PARCELO_CFG)
        for g in cfg["people_groups"]:
            g.setdefault("exclude", [])
        self.assertEqual(group_of("web/app/legal/page.tsx", cfg), "legal")  # первая подходящая группа
        self.assertEqual(group_of("web/app/faq/page.tsx", cfg), "site")
        self.assertIsNone(group_of("web/app/admin/x/page.tsx", cfg))      # exclude
        self.assertTrue(is_internal("wiki/a.md", cfg))
        self.assertFalse(is_internal("docs/staff/a.md", cfg))


class Inventory(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_main_repos_skip_worktrees_and_no_origin(self) -> None:
        repo = make_repo(self.root, "p", {"a.txt": "x"})
        sh(repo, "worktree", "add", "-q", "--detach", str(self.root / "p-wt"))
        (self.root / "loose").mkdir()
        sh(self.root / "loose", "init", "-q")
        self.assertEqual([r.name for r in main_repos(self.root)], ["p"])

    def test_survey_since_last_head(self) -> None:
        repo = make_repo(self.root, "p", {"a.txt": "x"})
        first = sh(repo, "rev-parse", "HEAD")
        commit(repo, {"src/b.js": "1"}, "b", push=True)
        sv = survey(repo, first, 7)
        self.assertEqual([c["subject"] for c in sv.commits], ["b"])
        self.assertEqual(sv.changed, ["src/b.js"])
        self.assertEqual(sv.base, first)
        fresh = survey(repo, None, 7)       # первый запуск — за 7 дней: оба коммита
        self.assertEqual(len(fresh.commits), 2)

    def test_parse_log(self) -> None:
        raw = "\x1eaaa\x1fone\n\nx.py\ny.md\n\x1ebbb\x1ftwo\n\nz.js\n"
        self.assertEqual(parse_log(raw)[0], {"sha": "aaa", "subject": "one", "files": ["x.py", "y.md"]})


class Targets(unittest.TestCase):
    def test_code_map_and_unmapped(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            repo = make_repo(root, "p", {"wiki/a.md": "a", "docs/client-answers/price.md": "10 €",
                                          "docs/staff/x.md": "s", "src/services/pricing/calc.js": "1"})
            base = sh(repo, "rev-parse", "HEAD")
            commit(repo, {"src/services/pricing/calc.js": "2", "src/other.js": "o"}, "c", push=True)
            cfg = json.loads(json.dumps(PARCELO_CFG))
            for g in cfg["people_groups"]:
                g.setdefault("exclude", [])
            tg = mechanics.targets(survey(repo, base, 7), cfg, None)
            self.assertIn("wiki/a.md", tg["internal"])
            self.assertEqual(tg["people"]["answers"]["files"], ["docs/client-answers/price.md"])
            self.assertNotIn("staff", tg["people"])
            self.assertEqual(tg["unmapped"], ["src/other.js"])
            cfg["people"] = False
            self.assertEqual(mechanics.targets(survey(repo, base, 7), cfg, None)["people"], {})

    def test_empty_anchor_diff_not_written(self) -> None:
        from helpers import make_ctx
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            repo = make_repo(root, "p", {"wiki/a.md": "a", "wiki/b.md": "b", "src/x.js": "1", "src/y.js": "1"})
            base = sh(repo, "rev-parse", "HEAD")
            commit(repo, {"src/x.js": "2", "wiki/b.md": "b2"}, "c", push=True)
            sv = survey(repo, base, 7)
            tg = {"internal": {"wiki/a.md": ["x"], "wiki/b.md": ["y"]}, "people": {}}
            drift = {"pages": [{"page": "wiki/a.md", "anchors": ["src/x.js"], "cursor": base},
                               {"page": "wiki/b.md", "anchors": ["src/y.js"], "cursor": base}]}
            folder = root / "export"
            text = mechanics.write_materials(make_ctx(root / "base", root / "scratch"), sv, tg, drift, folder)
            diffs = folder / ".sverka" / "diffs"
            self.assertTrue((diffs / "wiki__a.md.diff").read_text(encoding="utf-8").strip())
            self.assertFalse((diffs / "wiki__b.md.diff").exists())   # якорь src/y.js не менялся
            self.assertIn(".sverka/diffs/wiki__a.md.diff", text)
            self.assertIn("не менялись", text)


class Validate(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.repo = make_repo(root, "p", {"wiki/a.md": "старое", "docs/client-answers/price.md": "Цена 10 €.\n"})
        self.folder = root / "export"
        (self.folder / "docs/client-answers").mkdir(parents=True)
        (self.folder / "docs/client-answers/price.md").write_text("Цена 12 €.\n", encoding="utf-8")
        self.cfg = json.loads(json.dumps(PARCELO_CFG))
        for g in self.cfg["people_groups"]:
            g.setdefault("exclude", [])
        self.tg = {"internal": {"wiki/a.md": ["x"]}, "people": {"answers": {"files": [], "why": []}}}
        self.card = {"file": "docs/client-answers/price.md", "group": "answers", "before": "Цена 10 €.",
                     "after": "Цена 12 €.", "commit": "abc1234", "why": "тариф", "test_file": None}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_v(self, answer, patches, rejected=()):
        return validate.validate(answer, patches, self.cfg, self.tg, self.repo, "origin/main", self.folder, list(rejected))

    def test_good_card_and_internal(self) -> None:
        res = self.run_v({"internal": [{"file": "wiki/a.md", "changed": True}], "cards": [self.card]},
                         {"wiki/a.md": "+новое", "docs/client-answers/price.md": "+Цена 12 €."})
        self.assertEqual(res["fatal"], [])
        self.assertEqual(res["internal"], ["wiki/a.md"])
        self.assertEqual(res["checked"], ["wiki/a.md"])
        self.assertEqual(len(res["cards"]), 1)
        self.assertEqual(res["cards"][0]["fp"], validate.fingerprint(self.card["file"], "Цена 10 €.", "Цена 12 €."))

    def test_commit_not_sha_is_dropped(self) -> None:
        patches = {"docs/client-answers/price.md": "+Цена 12 €."}
        res = self.run_v({"cards": [dict(self.card, commit="неизвестен")]}, patches)
        self.assertEqual(res["cards"][0]["commit"], "")
        self.assertEqual(self.run_v({"cards": [self.card]}, patches)["cards"][0]["commit"], "abc1234")

    def test_fatal_cases(self) -> None:
        res = self.run_v({"cards": []}, {"src/x.js": "+1", "docs/client-answers/price.md": "+x"})
        self.assertEqual(len(res["fatal"]), 2)   # код и текст для людей без карточки
        res = self.run_v({"internal": [{"file": "wiki/a.md", "changed": True}]},
                         {"wiki/a.md": "+ключ sk-ant-" + "a" * 30})
        self.assertIn("секрет", res["fatal"][0])

    def test_dropped_cards(self) -> None:
        patches = {"docs/client-answers/price.md": "+Цена 12 €."}
        bad = dict(self.card, before="Цена 99 €.")
        self.assertIn("было", self.run_v({"cards": [bad]}, patches)["dropped"][0]["reason"])
        fp = validate.fingerprint(self.card["file"], self.card["before"], self.card["after"])
        self.assertIn("отклонил", self.run_v({"cards": [self.card]}, patches, [fp])["dropped"][0]["reason"])

    def test_rules(self) -> None:
        c = {"group": "answers", "before": "Заберёт курьер.", "after": "Заберёт курьер Correos Express."}
        self.assertTrue(validate.rule_violations(c, ["parcelo-bez-perevozchika"]))
        self.assertFalse(validate.rule_violations(dict(c, group="staff"), ["parcelo-bez-perevozchika"]))
        self.assertTrue(validate.rule_violations({"before": "менеджер", "after": "курьер"}, ["vega-bez-kurerov"]))
        self.assertTrue(validate.rule_violations({"before": "", "after": "Роман, пришлём Вам отчёт."}, ["roman-na-vy"]))
        self.assertFalse(validate.rule_violations({"before": "", "after": "Роман. Вам пришлём."}, ["roman-na-vy"]))


class Cards(unittest.TestCase):
    def test_select_order_and_limit(self) -> None:
        cs = [{"file": "s.md", "group": "staff", "before": "", "after": ""},
              {"file": "a.md", "group": "answers", "before": "цена 10 €", "after": "цена 12 €"},
              {"file": "b.md", "group": "answers", "before": "x", "after": "y"},
              {"file": "l.tsx", "group": "legal", "before": "", "after": ""}]
        rank = {"legal": 1, "answers": 3, "staff": 4}
        chosen, waiting = cardlib.select(cs, lambda c: rank[c["group"]], 3)
        self.assertEqual([c["file"] for c in chosen], ["l.tsx", "a.md", "b.md"])
        self.assertEqual([c["file"] for c in waiting], ["s.md"])
        self.assertEqual(cardlib.select(cs, lambda c: 1, -2)[0], [])

    def test_answers_and_expiry(self) -> None:
        old = (now_utc() - timedelta(days=15)).isoformat()
        card = {"project": "p", "file": "f", "group": "g", "before": "b", "after": "a", "fp": "fp1", "status": "open",
                "created": old}
        state = {"cards": {"c1": dict(card), "c2": dict(card), "c3": dict(card, created=now_utc().isoformat())},
                 "rejected": [], "revisit": {}}
        self.assertEqual(sorted(cardlib.expired(state, 14)), ["c1", "c2"])
        self.assertEqual(cardlib.apply_answer(state, "c1", "no", ""), "close")
        self.assertEqual(state["rejected"], ["fp1"])
        self.assertEqual(cardlib.apply_answer(state, "c1", "yes", ""), "none")   # уже отвечена
        self.assertEqual(cardlib.apply_answer(state, "c2", "fix", "короче"), "close")
        self.assertEqual(state["revisit"]["p"][0]["comment"], "короче")
        self.assertEqual(cardlib.apply_answer(state, "c3", "yes", ""), "ready-merge")
        self.assertEqual(cardlib.open_count(state), 1)   # c3 merging


class ModelPure(unittest.TestCase):
    def test_init_checks(self) -> None:
        ok = {"tools": ["Read", "Edit"], "mcp_servers": [], "permissionMode": "dontAsk"}
        self.assertIsNone(model.check_init(ok))
        self.assertIn("MCP", model.check_init(dict(ok, mcp_servers=[{"name": "gmail"}])))
        self.assertIn("Bash", model.check_init(dict(ok, tools=["Read", "Bash"])))
        self.assertIn("режим", model.check_init(dict(ok, permissionMode="default")))

    def test_cmd_has_no_bash(self) -> None:
        from common import load_ctx
        cmd = model.build_cmd(load_ctx(Path(tempfile.gettempdir()) / "nope"))
        self.assertNotIn("Bash", " ".join(cmd))
        self.assertIn("--restricted", cmd)
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "dontAsk")

    def test_parse_answer(self) -> None:
        data = model.parse_answer('Готово.\n```json\n{"cards": [], "internal": [{"file": "a", "changed": false}]}\n```')
        self.assertEqual(data["internal"][0]["file"], "a")
        self.assertEqual(data["notes"], [])
        with self.assertRaises(ValueError):
            model.parse_answer("нет json")

    def test_prompt_fills_all(self) -> None:
        text = model.build_prompt("p", "origin/main", "ВЫЖИМКА", ["vega-bez-kurerov"], [], [],
                                  [{"file": "f", "before": "b", "after": "a", "reason": "поправлю", "comment": "к"}])
        self.assertNotIn("{{", text)
        self.assertIn("ВЫЖИМКА", text)
        self.assertIn("менеджеры", text)


class GhPure(unittest.TestCase):
    def test_checks_state(self) -> None:
        self.assertEqual(ghops.checks_state([]), "none")
        self.assertEqual(ghops.checks_state([{"status": "IN_PROGRESS", "conclusion": ""}]), "pending")
        self.assertEqual(ghops.checks_state([{"status": "COMPLETED", "conclusion": "SUCCESS"},
                                             {"status": "COMPLETED", "conclusion": "SKIPPED"}]), "ok")
        self.assertEqual(ghops.checks_state([{"state": "FAILURE"}]), "failed")

    def test_has_ci(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            repo = make_repo(Path(t), "p", {"a": "x"})
            self.assertFalse(ghops.has_ci(repo, "origin/main"))
            commit(repo, {".github/workflows/ci.yml": "on:\n  pull_request:\n"}, "ci", push=True)
            self.assertTrue(ghops.has_ci(repo, "origin/main"))


class CleanupPure(unittest.TestCase):
    def test_busy_folder_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            repo = make_repo(Path(t), "p", {"a": "x"})
            wt1, wt2 = Path(t) / "w1", Path(t) / "w2"
            sh(repo, "worktree", "add", "-q", "--detach", str(wt1))
            sh(repo, "worktree", "add", "-q", "--detach", str(wt2))
            fake = lambda r: [{"path": str(wt1), "verdict": "candidate"}, {"path": str(wt2), "verdict": "candidate"},
                              {"path": "/x", "verdict": "keep", "reasons": ["есть изменения (1)"]}]
            todo = cleanup.plan([repo], fake, {str((wt2 / "sub").resolve())})
            self.assertEqual([w["path"] for w in todo["remove"]], [str(wt1)])
            self.assertEqual(len(todo["keep"]), 2)
            done = cleanup.remove(todo["remove"])
            self.assertTrue(done[0]["removed"])
            self.assertFalse(wt1.exists())


if __name__ == "__main__":
    unittest.main()
