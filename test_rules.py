import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import relay
import rules
from relay import Stop, run

SOURCE = """<!-- REPORelay:COMMON:BEGIN -->
# 通用规则

通用条款。
<!-- REPORelay:COMMON:END -->

<!-- REPORelay:DEVELOPMENT:BEGIN -->
# 代码开发规则

开发条款。
<!-- REPORelay:DEVELOPMENT:END -->

<!-- REPORelay:PROJECT:BEGIN -->
# 项目专有规则

主仓专有条款。
<!-- REPORelay:PROJECT:END -->
"""

COMMON = rules.digest("# 通用规则", ("", "通用条款。",))
DEVELOPMENT = rules.digest("# 代码开发规则", ("", "开发条款。",))


class Rules(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "代码"
        self.root.mkdir()
        self.source = self.root / "CLAUDE.md"
        self.source.write_text(SOURCE, encoding="utf-8")
        self.repo_path = self.root / "项目一"
        run(self.root, "init", "-b", "main", self.repo_path.name)
        run(self.repo_path, "config", "user.name", "测试")
        run(self.repo_path, "config", "user.email", "rules@example.invalid")
        (self.repo_path / "source").write_text("source")
        run(self.repo_path, "add", "source")
        run(self.repo_path, "commit", "-m", "开始")
        run(self.repo_path, "remote", "add", "origin", "git@github.com:alice/demo.git")
        self.repo = relay.inspect(self.repo_path)

    def doc(self):
        return rules.source(self.source)

    def plan(self, repo=None):
        return rules.preview(self.doc(), repo or self.repo)

    def names(self):
        return sorted(p.name for p in self.repo_path.iterdir() if p.name.endswith(".md"))

    def block(self, name, section="COMMON"):
        path = self.repo_path / name
        document = rules.parse(path.read_bytes(), path)
        part = document.sections[section]
        return "".join(document.lines[part.start:part.stop + 1])

    def test_digest_range_is_fixed(self):
        self.assertEqual(COMMON, "83ee53010f698f7748f9f332c1cd2a0105ff8099070ec987e23c82076e7a183d")
        self.assertEqual(DEVELOPMENT, "a0d0442551c6c34c741005815c97309f7084ae322976a113d04cd4193a792c03")

    def test_create_then_no_change(self):
        plan = self.plan()
        self.assertTrue(plan.first)
        self.assertEqual([f.action for f in plan.files], ["create", "create"])
        self.assertFalse(rules.execute(plan).failed)
        for name in ("CLAUDE.md", "AGENTS.md"):
            text = (self.repo_path / name).read_text(encoding="utf-8")
            self.assertIn(rules.comment("COMMON", COMMON), text)
            self.assertIn(rules.comment("DEVELOPMENT", DEVELOPMENT), text)
            self.assertIn("# 项目专有规则\n<!-- REPORelay:PROJECT:END -->", text)
            self.assertNotIn("主仓专有条款。", text)
        self.assertEqual(self.names(), ["AGENTS.md", "CLAUDE.md"])
        again = self.plan()
        self.assertFalse(again.writes)
        self.assertEqual(str(again), "无需变更 · 跳过 CLAUDE.md、跳过 AGENTS.md")
        stamp = (self.repo_path / "CLAUDE.md").stat().st_mtime_ns
        self.assertEqual(str(rules.execute(again)), "无需变更")
        self.assertEqual((self.repo_path / "CLAUDE.md").stat().st_mtime_ns, stamp)

    def test_update_one_shared_section_keeps_others(self):
        rules.execute(self.plan())
        before = self.block("CLAUDE.md", "DEVELOPMENT")
        project = self.block("AGENTS.md", "PROJECT")
        self.source.write_text(SOURCE.replace("通用条款。", "通用条款二。"), encoding="utf-8")
        plan = self.plan()
        self.assertEqual([(f.action, f.changed) for f in plan.files],
                         [("update", ("COMMON",)), ("update", ("COMMON",))])
        rules.execute(plan)
        self.assertEqual(self.block("CLAUDE.md", "DEVELOPMENT"), before)
        self.assertEqual(self.block("AGENTS.md", "PROJECT"), project)
        self.assertIn(rules.comment("COMMON", rules.digest("# 通用规则", ("", "通用条款二。",))),
                      (self.repo_path / "CLAUDE.md").read_text(encoding="utf-8"))

    def test_source_project_section_is_not_shared(self):
        rules.execute(self.plan())
        produced = (self.repo_path / "CLAUDE.md").read_bytes()
        self.source.write_text(SOURCE.replace("主仓专有条款。", "主仓专有条款二。"), encoding="utf-8")
        self.assertFalse(self.plan().writes)
        self.assertEqual((self.repo_path / "CLAUDE.md").read_bytes(), produced)

    def test_project_body_and_crlf_bom_are_preserved(self):
        rules.execute(self.plan())
        path = self.repo_path / "CLAUDE.md"
        text = path.read_text(encoding="utf-8").replace(
            "# 项目专有规则\n", "# 项目专有规则\n\n本项目自己的约定。\n")
        path.write_bytes(b"\xef\xbb\xbf" + text.replace("\n", "\r\n").encode("utf-8")[:-2])
        self.assertFalse(self.plan().writes)
        before = self.block("CLAUDE.md", "PROJECT")
        self.source.write_text(SOURCE.replace("通用条款。", "通用条款三。"), encoding="utf-8")
        self.assertFalse(rules.execute(self.plan()).failed)
        data = path.read_bytes()
        self.assertTrue(data.startswith(b"\xef\xbb\xbf"))
        self.assertFalse(data.endswith(b"\n"))
        updated = data.decode("utf-8-sig")
        self.assertIn("本项目自己的约定。", updated)
        self.assertIn("# 通用规则\r\n\r\n通用条款三。\r\n", updated)
        self.assertEqual(self.block("CLAUDE.md", "PROJECT"), before)

    def test_hand_edited_shared_section_pauses(self):
        rules.execute(self.plan())
        path = self.repo_path / "CLAUDE.md"
        path.write_text(path.read_text(encoding="utf-8").replace("通用条款。", "本地改过的条款。"),
                        encoding="utf-8")
        kept = (self.repo_path / "AGENTS.md").read_bytes()
        plan = self.plan()
        self.assertEqual(plan.kind(), "跳过")
        self.assertIn("COMMON 段校验值不符", plan.skip)
        with self.assertRaises(Stop):
            rules.execute(plan)
        self.assertEqual((self.repo_path / "AGENTS.md").read_bytes(), kept)

    def test_missing_digest_on_one_section_requires_review(self):
        rules.execute(self.plan())
        path = self.repo_path / "CLAUDE.md"
        path.write_text(path.read_text(encoding="utf-8").replace(
            rules.comment("COMMON", COMMON) + "\n", ""), encoding="utf-8")
        plan = self.plan()
        self.assertEqual(plan.kind(), "跳过")
        self.assertIn("校验值不完整", plan.skip)

    def test_unpartitioned_original_is_not_rewritten(self):
        path = self.repo_path / "CLAUDE.md"
        path.write_text("# 旧规则\n\n以前的内容。\n", encoding="utf-8")
        plan = self.plan()
        self.assertEqual(plan.kind(), "跳过")
        self.assertIn("未找到三段标记", plan.skip)
        self.assertEqual(self.names(), ["CLAUDE.md"])
        self.assertEqual(path.read_text(encoding="utf-8"), "# 旧规则\n\n以前的内容。\n")

    def test_malformed_markers_are_reported(self):
        path = self.repo_path / "CLAUDE.md"
        duplicate = SOURCE.replace(rules.end("COMMON") + "\n", rules.end("COMMON") + "\n\n"
                                   + rules.begin("COMMON") + "\n# 通用规则\n\n重复。\n"
                                   + rules.end("COMMON") + "\n")
        path.write_text(duplicate, encoding="utf-8")
        with self.assertRaises(Stop) as bad:
            rules.read(path)
        self.assertIn("标记位置不符", str(bad.exception))
        path.write_text(SOURCE.replace("# 通用规则", "# 通用规则（旧）"), encoding="utf-8")
        with self.assertRaises(Stop) as title:
            rules.read(path)
        self.assertIn("标题应写作", str(title.exception))
        path.write_text(SOURCE.replace("通用条款。", "  "), encoding="utf-8")
        with self.assertRaises(Stop) as empty:
            rules.read(path)
        self.assertIn("正文为空", str(empty.exception))
        path.write_bytes(SOURCE.encode("gbk"))
        with self.assertRaises(Stop) as gbk:
            rules.read(path)
        self.assertIn("不是 UTF-8", str(gbk.exception))
        path.write_text(SOURCE.replace("REPORelay:COMMON:BEGIN", "Reporelay:COMMON:BEGIN"),
                        encoding="utf-8")
        with self.assertRaises(Stop) as case:
            rules.read(path)
        self.assertIn("标记无法识别", str(case.exception))

    def test_unreadable_source_asks_for_organisation(self):
        self.source.unlink()
        with self.assertRaises(Stop) as missing:
            rules.source(self.source)
        self.assertIn("缺少 CLAUDE.md", str(missing.exception))
        self.source.write_text("# 还没分区\n", encoding="utf-8")
        with self.assertRaises(Stop) as plain:
            rules.source(self.source)
        self.assertIn("未找到三段标记", str(plain.exception))

    def test_staged_and_ignored_files_pause(self):
        rules.execute(self.plan())
        path = self.repo_path / "CLAUDE.md"
        path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        run(self.repo_path, "add", "CLAUDE.md")
        self.assertIn("已暂存改动", self.plan().skip)
        run(self.repo_path, "reset", "CLAUDE.md")
        (self.repo_path / ".gitignore").write_text("CLAUDE.md\nAGENTS.md\n", encoding="utf-8")
        plan = self.plan()
        self.assertEqual(plan.kind(), "跳过")
        self.assertIn("已被 Git 忽略", plan.skip)

    def test_second_file_failure_is_reported_per_file(self):
        plan = self.plan()
        real = rules._replace
        calls = []

        def flaky(path, data):
            calls.append(path.name)
            if len(calls) == 2:
                raise OSError("磁盘已满")
            return real(path, data)

        with patch("rules._replace", side_effect=flaky):
            result = rules.execute(plan)
        self.assertTrue(result.failed)
        self.assertIn("新建 CLAUDE.md", result.lines[0])
        self.assertIn("写入失败 AGENTS.md", result.lines[1])
        self.assertTrue((self.repo_path / "CLAUDE.md").is_file())
        self.assertFalse((self.repo_path / "AGENTS.md").exists())
        repaired = self.plan()
        self.assertEqual([(f.path.name, f.action) for f in repaired.files],
                         [("CLAUDE.md", "none"), ("AGENTS.md", "create")])
        rules.execute(repaired)
        self.assertTrue((self.repo_path / "AGENTS.md").is_file())

    def test_changes_after_preview_are_refused(self):
        plan = self.plan()
        self.source.write_text(SOURCE.replace("通用条款。", "预览后改的来源。"), encoding="utf-8")
        with self.assertRaises(Stop) as changed:
            rules.execute(plan)
        self.assertIn("在预览后已变化", str(changed.exception))
        self.assertFalse((self.repo_path / "CLAUDE.md").exists())
        self.source.write_text(SOURCE, encoding="utf-8")
        rules.execute(self.plan())
        self.source.write_text(SOURCE.replace("通用条款。", "通用条款二。"), encoding="utf-8")
        later = rules.preview(self.doc(), relay.inspect(self.repo_path))
        path = self.repo_path / "AGENTS.md"
        path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        with self.assertRaises(Stop) as touched:
            rules.execute(later)
        self.assertIn("在预览后已变化", str(touched.exception))

    def test_git_index_and_history_untouched(self):
        rules.execute(self.plan())
        before = (run(self.repo_path, "ls-files", "-s"), run(self.repo_path, "rev-parse", "HEAD"))
        self.source.write_text(SOURCE.replace("通用条款。", "通用条款二。"), encoding="utf-8")
        rules.execute(self.plan())
        after = (run(self.repo_path, "ls-files", "-s"), run(self.repo_path, "rev-parse", "HEAD"))
        self.assertEqual(before, after)
        self.assertEqual(sorted(run(self.repo_path, "status", "--porcelain").splitlines()),
                         ["?? AGENTS.md", "?? CLAUDE.md"])

    def test_each_repository_is_independent(self):
        second = self.root / "项目二"
        run(self.root, "init", "-b", "main", second.name)
        run(second, "config", "user.name", "测试")
        run(second, "config", "user.email", "rules@example.invalid")
        run(second, "commit", "--allow-empty", "-m", "开始")
        run(second, "remote", "add", "origin", "git@github.com:alice/demo-two.git")
        other = relay.inspect(second)
        for repo in (self.repo, other):
            self.assertFalse(rules.execute(self.plan(repo)).failed)
        for path in (self.repo_path, second):
            self.assertEqual(rules.read(path / "AGENTS.md").sections["COMMON"].digest, COMMON)
        nested = self.repo_path / "子目录"
        nested.mkdir()
        (nested / "CLAUDE.md").write_text("# 子目录自己的规则\n", encoding="utf-8")
        self.source.write_text(SOURCE.replace("开发条款。", "开发条款二。"), encoding="utf-8")
        rules.execute(self.plan(other))
        self.assertEqual((nested / "CLAUDE.md").read_text(encoding="utf-8"), "# 子目录自己的规则\n")
        self.assertNotIn("开发条款二。", (self.repo_path / "CLAUDE.md").read_text(encoding="utf-8"))

    def test_differently_cased_file_pauses(self):
        (self.repo_path / "claude.md").write_text(SOURCE, encoding="utf-8")
        plan = self.plan()
        self.assertEqual(plan.kind(), "跳过")
        self.assertIn("不同大小写", plan.skip)

    def test_no_network_commands(self):
        calls, real = [], relay.run

        def spy(path, *args, **kwargs):
            calls.append(args[0])
            return real(path, *args, **kwargs)

        with patch("relay.run", side_effect=spy):
            rules.execute(self.plan())
        self.assertFalse({"fetch", "push", "ls-remote", "pull", "clone"} & set(calls))


if __name__ == "__main__":
    unittest.main()