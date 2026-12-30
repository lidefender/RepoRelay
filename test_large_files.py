import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from large_files import check_committed_large_files
from relay import MAX_SIZE, Repo, Stop, run
from test_helpers import remove_file


class CommittedLargeFiles(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        config = self.base / "config"
        config.write_text("[user]\n name = Test\n email = test@example.invalid\n", encoding="utf-8")
        env = patch.dict(os.environ, GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM="1")
        env.start()
        self.addCleanup(env.stop)
        self.path = self.base / "中文 仓库"
        run(self.base, "init", "-b", "main", str(self.path))
        self.repo = Repo(self.path, "main", "origin", "main", "", "")

    def file(self, name, size=MAX_SIZE + 1):
        path = self.path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as stream:
            stream.truncate(size)
        run(self.path, "add", "--", name)

    def commit(self):
        run(self.path, "commit", "-m", "测试")
        self.repo = replace(self.repo, head=run(self.path, "rev-parse", "HEAD"))
        return self.repo.head

    def test_boundary_and_summary(self):
        name = "资源 文件/新 图片.png"
        self.file(name, 10485760)
        first = self.commit()
        self.assertFalse(check_committed_large_files(self.repo).has_issues)
        self.file(name, 10485761)
        self.file("build/相同.zip")
        second = self.commit()
        with patch("large_files.run", wraps=run) as calls:
            report = check_committed_large_files(self.repo, first)
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(calls.call_args.kwargs["data"].count(b"\n"), 1)
        self.assertTrue(report.has_issues)
        self.assertEqual(report.repo_path, self.path)
        self.assertIn("2 项", report.summary)
        self.assertEqual({item.path for item in report.items}, {name, "build/相同.zip"})
        for item in report.items:
            self.assertEqual((item.repo_path, item.commit, item.size), (self.path, second, 10485761))
            self.assertIn("MiB", item.size_text)
            self.assertIn("不会自动改写", item.advice)
            self.assertEqual(report.advice, item.advice)

    def test_deleted_first_push_and_upstream(self):
        self.file("base", 1)
        base = self.commit()
        self.file("历史.bin")
        added = self.commit()
        run(self.path, "rm", "历史.bin")
        self.commit()
        for upstream in ("", base):
            report = check_committed_large_files(self.repo, upstream)
            self.assertEqual([(x.commit, x.path) for x in report.items], [(added, "历史.bin")])
        self.assertFalse(check_committed_large_files(self.repo, added).has_issues)

    def test_merge_side_and_new_result(self):
        self.file("base", 1)
        self.commit()
        run(self.path, "switch", "-c", "side")
        self.file("侧线")
        side = self.commit()
        run(self.path, "switch", "main")
        self.file("主线")
        main = self.commit()
        run(self.path, "merge", "--no-commit", "side")
        self.file("合并 新增")
        merge = self.commit()
        for upstream, other, name in ((main, side, "侧线"), (side, main, "主线")):
            items = check_committed_large_files(self.repo, upstream).items
            self.assertCountEqual([(x.commit, x.path) for x in items],
                                  [(other, name), (merge, "合并 新增")])

    def test_modes_and_inherited_blob(self):
        self.file("large")
        base = self.commit()
        blob = run(self.path, "rev-parse", "HEAD:large")
        for mode, oid, name in (("120000", blob, "link"), ("160000", base, "sub"),
                                ("100755", blob, "large")):
            run(self.path, "update-index", "--add", "--cacheinfo", mode, oid, name)
        self.commit()
        self.assertFalse(check_committed_large_files(self.repo, base).has_issues)

    def test_read_only_and_independent_repositories(self):
        self.file("历史")
        self.commit()
        self.file("未提交")
        (self.path / "历史").write_bytes(b"dirty")
        (self.path / "未跟踪").write_bytes(b"new")

        def state():
            return (run(self.path, "show-ref", "--head"), run(self.path, "symbolic-ref", "HEAD"),
                    run(self.path, "rev-list", "--all"), (self.path / ".git/index").read_bytes(),
                    [(p.name, p.read_bytes()) for p in sorted(self.path.iterdir()) if p.is_file()])

        before = state()
        self.assertEqual([x.path for x in check_committed_large_files(self.repo).items], ["历史"])
        self.assertEqual(before, state())
        other = self.base / "empty"
        run(self.base, "init", "-b", "main", str(other))
        empty = check_committed_large_files(replace(self.repo, path=other, head=""))
        self.assertFalse(empty.has_issues)
        self.assertEqual(empty.repo_path, other)

    def test_bad_repo_and_missing_blob(self):
        with self.assertRaisesRegex(Stop, "检查失败"):
            check_committed_large_files(replace(self.repo, path=self.base / "missing"))
        self.file("lost", 2)
        self.commit()
        oid = run(self.path, "rev-parse", "HEAD:lost")
        remove_file(self.path / ".git/objects" / oid[:2] / oid[2:])
        with self.assertRaisesRegex(Stop, "无法读取文件对象.*" + oid):
            check_committed_large_files(self.repo)

    def test_invalid_path_encoding(self):
        with patch("large_files.run", side_effect=UnicodeDecodeError("utf8", b"\xff", 0, 1, "invalid")):
            with self.assertRaisesRegex(Stop, "无法按 UTF-8 解析"):
                check_committed_large_files(replace(self.repo, head="1" * 40))
