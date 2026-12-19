import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import catalog
import manifest
from accounts import owner
from relay import Identity, Stop, code_tracked_dirs, inspect, run


def encoded(data):
    return json.dumps(data, ensure_ascii=False).encode()


class Catalog(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "code"
        self.root.mkdir()
        self.file = self.root / catalog.FILENAME
        self.data = {
            "alice": {"note": "保留", "extra": {"keep": 1},
                      "repositories": {"中文目录": "https://github.com/alice/other-name"}},
            "lidefender": {"repositories": {"code": "https://github.com/lidefender/code",
                                          "新代基础知识": "https://github.com/lidefender/syntecclub"}}}
        self.file.write_bytes(encoded(self.data))
        self.key = Identity("", "", frozenset())
        config = self.base / "config"
        config.write_text("[user]\n name = tester\n email = test@example.invalid\n")
        env = patch.dict(os.environ, GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM="1")
        env.start()
        self.addCleanup(env.stop)
        self.source = self.base / "source"
        run(self.base, "init", "-b", "develop", "source")
        (self.source / "readme").write_text("remote")
        run(self.source, "add", "readme")
        run(self.source, "commit", "-m", "initial")

    def local(self, path, *args, **kwargs):
        if args[0] != "clone":
            return run(path, *args, **kwargs)
        url, target = args[-2:]
        self.assertNotIn("--branch", args)
        if url.endswith("/fail.git"):
            raise Stop("模拟远端拒绝")
        run(path, *args[:-2], str(self.source), target)
        run(Path(target), "remote", "set-url", "origin", url)
        return ""

    def test_default_branch_and_sibling(self):
        run(self.root, "init", "-b", "main")
        url = "ssh://git@ssh.github.com:443/lidefender/code.git"
        run(self.root, "remote", "add", "origin", url)
        self.assertEqual(owner(url), "lidefender")
        self.assertEqual(code_tracked_dirs(inspect(self.root)), set())
        self.assertTrue(manifest.same_remote(url, "https://github.com/lidefender/code"))
        book = catalog.load(self.file)
        child, root, sibling = book.entries
        self.assertEqual(catalog.assess(self.root, book)[root], catalog.MATCH)
        self.assertEqual(sibling.target(self.root), self.base / "新代基础知识")
        results = {}
        with patch("catalog.run", side_effect=self.local):
            catalog.restore(self.root, book, {e:self.key for e in book.entries}, results.__setitem__)
        self.assertEqual(results[self.root], "已有匹配仓库，未修改")
        for entry in (child, sibling):
            path = entry.target(self.root)
            self.assertEqual(results[path], "克隆完成 · develop")
            self.assertEqual((path / "readme").read_text(), "remote")
            self.assertEqual(inspect(path).url, entry.url)
        self.assertEqual(set(catalog.assess(self.root, book).values()), {catalog.MATCH})

    def test_parallel_check_keeps_order_and_checks_origin(self):
        book = catalog.load(self.file)
        child, root, sibling = book.entries
        run(self.root, "init", "-b", "main")
        run(self.root, "remote", "add", "origin", child.url)
        run(self.root, "remote", "add", "upstream", root.url)
        run(self.root, "config", "branch.main.remote", "upstream")
        run(self.root, "config", "branch.main.merge", "refs/heads/main")
        self.assertEqual(inspect(self.root).url, root.url)
        states = catalog.assess(self.root, book)
        self.assertEqual(tuple(states), book.entries)
        self.assertIn("不匹配", states[root])
        self.assertEqual(states[child], catalog.MISSING)
        self.assertEqual(states[sibling], catalog.MISSING)

    def test_assess_reuses_known_urls_without_git_calls(self):
        book = catalog.load(self.file)
        child, root, sibling = book.entries
        run(self.root, "init", "-b", "main")
        run(self.root, "remote", "add", "origin", root.url)
        with patch("catalog.run", wraps=run) as calls:
            states = catalog.assess(self.root, book, known_urls={self.root: root.url})
        self.assertEqual(calls.call_count, 0)
        self.assertEqual(states[root], catalog.MATCH)
        with patch("catalog.run", wraps=run) as calls:
            mismatch = catalog.assess(self.root, book, known_urls={self.root: child.url})
        self.assertEqual(calls.call_count, 0)
        self.assertIn("不匹配", mismatch[root])

    def test_validation(self):
        good = "https://github.com/alice/X"
        def item(name, url=good):
            return {"alice": {"repositories": {name: url}}}
        invalid = [item(key) for key in ["..", ".", "../other", "a/../../b", ".git/x", "COM1",
                                         "x/.git", "bad\\name", "C:/outside", "/tmp", ""]]
        invalid += [item("foo", url) for url in ["https://github.com/bob/X", "https://me@github.com/alice/X",
            "https://github.com/alice/X?q=1", "https://elsewhere/alice/X", "git@github.com:alice/.."]]
        invalid += [{"alice":{"repositories":{"t":good}, "locations":{"t":"sibling"}}},
                    {"alice":{"repositories":{"a":good,"b":good}}},
                    dict(item("X"), bob={"repositories":{"x":"https://github.com/bob/name"}})]
        for data in invalid:
            with self.assertRaises(Stop, msg=data):
                catalog.parse(encoded(data))
        with self.assertRaisesRegex(Stop, "重复"):
            catalog.parse(b'{"a":{},"a":{}}')

    def test_parent_failure_and_conflict(self):
        self.file.write_bytes(encoded({"alice":{"repositories":{
            "bad":"https://github.com/alice/fail", "bad/nested":"https://github.com/alice/nested",
            "ok":"https://github.com/alice/ok", "keep":"https://github.com/alice/keep"}}}))
        book = catalog.load(self.file)
        keep = self.root / "keep"
        keep.mkdir()
        (keep / "data").write_text("draft")
        results = {}
        with patch("catalog.run", side_effect=self.local):
            catalog.restore(self.root, book, {e:self.key for e in book.entries}, results.__setitem__)
        self.assertIn("模拟", str(results[self.root / "bad"]))
        self.assertIn("父仓库", str(results[self.root / "bad/nested"]))
        self.assertIn("克隆完成", results[self.root / "ok"])
        self.assertIn("非空", str(results[keep]))
        self.assertEqual((keep / "data").read_text(), "draft")
        self.assertFalse((self.root / "bad").exists())
        run(keep, "init", "-b", "main")
        run(keep, "remote", "add", "origin", "git@github.com:other/project.git")
        self.assertIn("不匹配", catalog.assess(self.root, book)[book.entries[-1]])

    def test_worktree_links_and_change(self):
        book = catalog.load(self.file)
        entry = book.entries[0]
        path = entry.target(self.root)
        run(self.source, "worktree", "add", "--detach", str(path))
        self.assertIn("工作树", catalog.assess(self.root, book)[entry])
        if os.name != "nt":
            link = book.entries[-1].target(self.root)
            link.symlink_to(self.source, target_is_directory=True)
            self.assertIn("链接", catalog.assess(self.root, book)[book.entries[-1]])
        self.file.write_bytes(b"{}")
        with self.assertRaisesRegex(Stop, "变化"):
            catalog.restore(self.root, book, {entry:self.key}, lambda *a: None)

    def test_discover_registers_once_and_preserves_existing_mappings(self):
        def repo(name, url):
            return SimpleNamespace(path=self.root / name, url=url)
        candidates = [repo("tools/utility", "ssh://git@ssh.github.com:443/alice/utility.git"),
                      repo("second", "git@github.com:Bob/second.git"),
                      repo("dup", "https://github.com/alice/other-name"),
                      repo("中文目录", "git@github.com:alice/wrong.git"),
                      repo("outside", "https://example.invalid/other/project"),
                      repo("bad", "https://secret@github.com/alice/bad.git")]
        repos = {r.path:r for r in candidates}
        book = catalog.load(self.file)
        self.assertEqual(catalog.discover(self.root, None, repos), (None, []))
        self.assertEqual(catalog.discover(self.root, book, repos)[0], book)
        repos[self.root] = repo(".", "https://github.com/lidefender/code")
        with patch("catalog.os.replace", wraps=os.replace) as write:
            new, messages = catalog.discover(self.root, book, repos)
            self.assertEqual(len(new.entries), len(book.entries) + 2)
            self.assertIn("未重复添加", str(messages))
            self.assertIn("未覆盖", str(messages))
            self.assertNotIn("secret", str(messages))
            again, _ = catalog.discover(self.root, new, repos)
            self.assertEqual(again, new)
            write.assert_called_once()
        self.assertEqual(json.loads(new.raw)["alice"]["extra"], {"keep": 1})
        self.assertNotIn("secret", new.raw.decode())
        self.assertEqual(json.loads(new.raw)["Bob"]["repositories"]["second"], "https://github.com/Bob/second")
        with self.assertRaisesRegex(Stop, "变动"):
            catalog.discover(self.root, book, repos)
        self.assertEqual(self.file.read_bytes(), new.raw)

    def test_register_after_publish(self):
        old = self.file.read_bytes()
        repo = SimpleNamespace(path=self.root / "tools/Example", url="git@github.com:Alice/new-name.git")
        catalog.register(self.root, repo, old)
        current = self.file.read_bytes()
        self.assertEqual(json.loads(current)["alice"]["repositories"]["tools/Example"],
                         "https://github.com/Alice/new-name")
        self.assertEqual(json.loads(current)["alice"]["extra"], {"keep": 1})
        self.assertIn("相同", catalog.register(self.root, repo, current))
        with self.assertRaisesRegex(Stop, "修改"):
            catalog.register(self.root, repo, old)
        repo.url = "git@github.com:other/name.git"
        with self.assertRaisesRegex(Stop, "覆盖"):
            catalog.register(self.root, repo, current)
        self.assertEqual(self.file.read_bytes(), current)
        self.file.unlink()
        catalog.register(self.root, repo, None)
        self.assertEqual(len(catalog.load(self.file).entries), 2)

    def test_external_relative_and_cross_drive_catalog(self):
        ext_rel = self.base / "myagent"
        ext_repo = SimpleNamespace(path=ext_rel, url="git@github.com:alice/myagent.git")
        root_repo = SimpleNamespace(path=self.root, url="https://github.com/lidefender/code")
        book = catalog.load(self.file)
        new_book, _ = catalog.discover(self.root, book, {self.root: root_repo, ext_rel: ext_repo})
        raw_data = json.loads(new_book.raw.decode("utf-8"))
        self.assertEqual(raw_data["alice"]["locations"]["myagent"], "external")
        self.assertEqual(raw_data["alice"]["relative"]["myagent"], "../myagent")

        ext_entry = next(e for e in new_book.entries if e.name == "myagent")
        self.assertEqual(ext_entry.target(self.root), ext_rel)
        self.assertEqual(catalog.assess(self.root, new_book)[ext_entry], catalog.MISSING)

        manual_dir = self.base / "custom" / "myagent-copy"
        results = {}
        with patch("catalog.run", side_effect=self.local):
            catalog.restore(self.root, new_book, {ext_entry: self.key}, results.__setitem__,
                            target_overrides={ext_entry: manual_dir})
        self.assertEqual(results[manual_dir], "克隆完成 · develop")
        self.assertEqual(catalog.assess(self.root, new_book, overrides={ext_entry: manual_dir})[ext_entry], catalog.MATCH)

        def fake_splitdrive(p):
            return ("E:", p) if "otherdrive" in str(p) else ("D:", p)

        with patch("catalog.os.path.splitdrive", side_effect=fake_splitdrive):
            self.assertEqual(catalog.relative_external_path(Path("D:/code"), Path("E:/otherdrive/app")), "")
            self.assertEqual(catalog.relative_external_path(Path("D:/a/code"), Path("D:/a/myagent")), "../myagent")

        cross_data = {
            "alice": {
                "repositories": {"cross": "https://github.com/alice/cross"},
                "locations": {"cross": "external"},
            }
        }
        cross_book = catalog.Book(self.file, encoded(cross_data), catalog.parse(encoded(cross_data))[1])
        cross_entry = cross_book.entries[0]
        self.assertIsNone(cross_entry.target(self.root))
        self.assertEqual(catalog.assess(self.root, cross_book)[cross_entry], catalog.MISSING)

        for bad_rel in ("C:/foo", "/tmp/x", "inside", "../.git", "../a/../b"):
            bad = {"alice": {"repositories": {"ext": "https://github.com/alice/ext"},
                             "locations": {"ext": "external"}, "relative": {"ext": bad_rel}}}
            with self.assertRaises(Stop, msg=bad_rel):
                catalog.parse(encoded(bad))

    def test_custom_catalog_file_discover_and_register(self):
        custom_dir = self.base / "custom_meta"
        custom_dir.mkdir()
        custom_file = custom_dir / "my-catalog.json"
        custom_file.write_bytes(encoded({"alice": {"repositories": {}}}))
        book = catalog.load(custom_file)
        repo1 = SimpleNamespace(path=self.root / "r1", url="git@github.com:alice/r1.git")
        repo2 = SimpleNamespace(path=self.root / "r2", url="git@github.com:alice/r2.git")
        updated, _ = catalog.discover(self.root, book, {repo1.path: repo1}, file=custom_file)
        self.assertEqual(updated.file, custom_file)
        msg = catalog.register(self.root, repo2, updated.raw, file=custom_file)
        self.assertIn("my-catalog.json", msg)
        data = json.loads(custom_file.read_text(encoding="utf-8"))
        self.assertIn("r1", data["alice"]["repositories"])
        self.assertIn("r2", data["alice"]["repositories"])
