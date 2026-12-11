"""Тесты drift.py: python3 -I -m unittest discover -s ~/.claude/tools/wiki-drift -p 'test_*.py'."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import drift  # noqa: E402


def sh(repo: Path, *args: str) -> str:
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, env=env).stdout.strip()


class Pure(unittest.TestCase):
    def setUp(self) -> None:
        self.pat = drift.ext_pattern(drift.DEFAULT_EXT)

    def test_longest_extension_first(self) -> None:
        refs = drift.extract_refs("см. `web/lib/i18n.tsx` и data/x.jsonl", self.pat)
        self.assertEqual(set(refs), {"web/lib/i18n.tsx", "data/x.jsonl"})

    def test_line_refs(self) -> None:
        refs = drift.extract_refs("chat_memory/keys_file.py:177 и docs/a/b.py#L47 и c/d.py", self.pat)
        self.assertEqual(refs, {"chat_memory/keys_file.py": True, "docs/a/b.py": True, "c/d.py": False})

    def test_skips_private_templates_globs_urls(self) -> None:
        text = ("private/x/y.py chat_memory/data/chats/<код>.toml tools/*/server.py "
                "https://github.com/a/b/blob/main/src/x.py ~/.claude/tools/handoff/measure.py")
        self.assertEqual(drift.extract_refs(text, self.pat), {})

    def test_skips_domains_without_scheme(self) -> None:
        self.assertEqual(drift.extract_refs("www.a.es/x.html и example.com/b.js", self.pat), {})

    def test_resolve(self) -> None:
        files = {"src/a/orders.js", "src/b/orders.js", "src/services/assistant/clientDraft.js", "x.py"}
        tail: dict = {}
        for f in files:
            tail.setdefault(f.rsplit("/", 1)[-1], []).append(f)
        self.assertEqual(drift.resolve_path("x.py", files, tail), ("exact", "x.py"))
        self.assertEqual(drift.resolve_path("assistant/clientDraft.js", files, tail),
                         ("tail", "src/services/assistant/clientDraft.js"))
        self.assertEqual(drift.resolve_path("x/orders.js", files, tail), ("broken", None))
        self.assertEqual(drift.resolve_path("orders.js", files, tail), ("ambiguous", None))
        self.assertEqual(drift.resolve_path("a/orders.js", files, tail), ("tail", "src/a/orders.js"))

    def test_meta_frontmatter_and_comment(self) -> None:
        fm = "---\ntitle: X\nverified_commit: abc\ndrift_skip: [a/b.py, c/d.py]\n---\nтекст"
        m = drift.parse_meta(fm)
        self.assertEqual((m["verified_commit"], m["drift_skip"]), ("abc", ["a/b.py", "c/d.py"]))
        cm = "# Х\nтекст\n<!-- drift_add: e/f.py -->\n\n<!-- verified_commit: def · verified_at: 2026-12-11 -->\n"
        m = drift.parse_meta(cm)
        self.assertEqual((m["verified_commit"], m["verified_at"], m["drift_add"]), ("def", "2026-12-11", ["e/f.py"]))

    def test_set_stamp_keeps_updated(self) -> None:
        fm = "---\ntitle: X\nupdated: 2026-11-01\nverified_commit: old\n---\nтекст\n"
        out = drift.set_stamp(fm, "new", "2026-12-11")
        self.assertIn("updated: 2026-11-01", out)
        self.assertEqual(drift.parse_meta(out)["verified_commit"], "new")
        self.assertEqual(out.count("verified_commit"), 1)
        plain = "# Инструкция\nтекст\n"
        twice = drift.set_stamp(drift.set_stamp(plain, "a1", "2026-12-10"), "b2", "2026-12-11")
        self.assertEqual(twice.count("verified_commit"), 1)
        self.assertEqual(drift.parse_meta(twice)["verified_commit"], "b2")


class Repo(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        sh(self.repo, "init", "-q", "-b", "main")
        (self.repo / "wiki").mkdir()
        (self.repo / "src").mkdir()
        (self.repo / "wiki/.drift.json").write_text(json.dumps({"include": ["wiki/*.md", "docs/howto/*.md"],
                                                                "anchor_ignore": ["src/noise.py"]}))
        (self.repo / "src/a.py").write_text("x = 1\n")
        (self.repo / "src/noise.py").write_text("n = 1\n")
        (self.repo / "wiki/page.md").write_text("---\ntitle: P\nupdated: 2026-11-01\n---\nКод: `src/a.py:1`, src/noise.py\n")
        (self.repo / "wiki/gone.md").write_text("---\ntitle: G\n---\nФайл src/old.py\n")
        sh(self.repo, "add", "-A")
        sh(self.repo, "commit", "-qm", "init")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_report(self, **kw: object) -> dict:
        cfg = drift.load_config(self.repo)
        rows = drift.report(self.repo, cfg, "main", kw.get("pages"), kw.get("paths"))
        return {r["page"]: r for r in rows}

    def commit_code(self, text: str, msg: str) -> None:
        (self.repo / "src/a.py").write_text(text)
        sh(self.repo, "commit", "-qam", msg)

    def test_fresh_lag_stamp_cycle(self) -> None:
        self.assertEqual(self.run_report()["wiki/page.md"]["status"], "fresh")
        self.commit_code("x = 2\n", "change a")
        row = self.run_report()["wiki/page.md"]
        self.assertEqual((row["status"], row["lag"], row["fragile"]), ("lag", 1, ["src/a.py"]))
        self.assertEqual(row["anchors"], ["src/a.py"])  # noise.py — в anchor_ignore
        self.assertEqual(drift.cmd_stamp(self.repo, "main", ["wiki/page.md"]), 0)
        sh(self.repo, "commit", "-qam", "stamp")
        row = self.run_report()["wiki/page.md"]
        self.assertEqual((row["status"], row["stamped"]), ("fresh", True))

    def test_text_edit_after_stamp_does_not_reset(self) -> None:
        drift.cmd_stamp(self.repo, "main", ["wiki/page.md"])
        sh(self.repo, "commit", "-qam", "stamp")
        self.commit_code("x = 3\n", "change a")
        p = self.repo / "wiki/page.md"
        p.write_text(p.read_text() + "опечатка исправлена\n")
        sh(self.repo, "commit", "-qam", "typo")
        self.assertEqual(self.run_report()["wiki/page.md"]["status"], "lag")

    def test_invalid_stamp_falls_back(self) -> None:
        p = self.repo / "wiki/page.md"
        p.write_text(p.read_text().replace("updated:", "verified_commit: 0123456789abcdef0123456789abcdef01234567\nupdated:"))
        sh(self.repo, "commit", "-qam", "bad stamp")
        row = self.run_report()["wiki/page.md"]
        self.assertEqual((row["invalid_stamp"], row["status"]), (True, "fresh"))

    def test_broken_and_skip(self) -> None:
        self.assertEqual(self.run_report()["wiki/gone.md"]["broken"], ["src/old.py"])
        p = self.repo / "wiki/gone.md"
        p.write_text("---\ntitle: G\ndrift_skip: [src/old.py]\n---\nФайл src/old.py удалили 20.11\n")
        sh(self.repo, "commit", "-qam", "skip")
        self.assertNotIn("wiki/gone.md", self.run_report())

    def test_paths_and_since_filter(self) -> None:
        self.commit_code("x = 4\n", "change a")
        self.assertEqual(list(self.run_report(paths={"src/a.py"})), ["wiki/page.md"])
        self.assertEqual(self.run_report(paths={"src/other.py"}), {})
        files = drift.changed_since(self.repo, "main", "2000-01-01T00:00:00Z")
        self.assertIn("src/a.py", files)

    def test_howto_without_frontmatter(self) -> None:
        (self.repo / "docs/howto").mkdir(parents=True)
        (self.repo / "docs/howto/run.md").write_text("# Как запустить\n`src/a.py`\n")
        sh(self.repo, "add", "-A")
        sh(self.repo, "commit", "-qm", "howto")
        drift.cmd_stamp(self.repo, "main", ["docs/howto/run.md"])
        self.assertTrue((self.repo / "docs/howto/run.md").read_text().rstrip().endswith("-->"))
        sh(self.repo, "commit", "-qam", "stamp howto")
        self.assertTrue(self.run_report()["docs/howto/run.md"]["stamped"])

    def test_fields_lost_warning(self) -> None:
        drift.cmd_stamp(self.repo, "main", ["wiki/page.md"])
        sh(self.repo, "commit", "-qam", "stamp")
        (self.repo / "wiki/page.md").write_text("---\ntitle: P\n---\nпереписано\n")
        out = subprocess.run([sys.executable, "-I", str(Path(drift.__file__)), "fields", "wiki/page.md",
                              "--repo", str(self.repo), "--ref", "main"], capture_output=True, text=True).stdout
        self.assertIn("поля сверки потеряны", out)

    def test_repo_name_prefix(self) -> None:
        p = self.repo / "wiki/page.md"
        p.write_text(p.read_text() + f"и {self.repo.name}/src/a.py\n")
        sh(self.repo, "commit", "-qam", "prefix")
        row = self.run_report()["wiki/page.md"]
        self.assertEqual((row["broken"], row["anchors"]), ([], ["src/a.py"]))

    def test_worktree_prefix(self) -> None:
        p = self.repo / "wiki/page.md"
        p.write_text(p.read_text() + f"и {self.repo.name}/src/a.py\n")
        sh(self.repo, "commit", "-qm", "prefix", "-a")
        with tempfile.TemporaryDirectory() as other:
            wt = Path(other) / "wt-другое-имя"
            sh(self.repo, "worktree", "add", "-q", "--detach", str(wt), "main")
            rows = {r["page"]: r for r in drift.report(wt, drift.load_config(wt), "main", None, None)}
            sh(self.repo, "worktree", "remove", "--force", str(wt))
        self.assertEqual((rows["wiki/page.md"]["broken"], rows["wiki/page.md"]["anchors"]), ([], ["src/a.py"]))

    def test_disabled_without_config(self) -> None:
        sh(self.repo, "rm", "-q", "wiki/.drift.json")
        sh(self.repo, "commit", "-qm", "off")
        out = subprocess.run([sys.executable, "-I", str(Path(drift.__file__)), "--repo", str(self.repo)],
                             capture_output=True, text=True)
        self.assertEqual((out.returncode, "выключено" in out.stdout), (0, True))

    def test_config_from_ref_when_folder_is_behind(self) -> None:
        (self.repo / "wiki/.drift.json").unlink()  # папка «отстала»: файла нет, а в ветке он есть
        out = subprocess.run([sys.executable, "-I", str(Path(drift.__file__)), "--repo", str(self.repo),
                              "--ref", "main"], capture_output=True, text=True).stdout
        self.assertIn("вики и код:", out)
        self.assertEqual(drift.load_config(self.repo, "main")["anchor_ignore"], ["src/noise.py"])

    def test_cli_json(self) -> None:
        self.commit_code("x = 5\n", "change a")
        out = subprocess.run([sys.executable, "-I", str(Path(drift.__file__)), "--repo", str(self.repo),
                              "--ref", "main", "--json"], capture_output=True, text=True).stdout
        data = json.loads(out)
        self.assertEqual(data["fix_limit"], 5)
        self.assertIn("wiki/page.md", [r["page"] for r in data["pages"]])


if __name__ == "__main__":
    unittest.main()
