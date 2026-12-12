import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import manifest
from relay import Stop, batch, inspect, preview, publish, pull, run, scan


class Local(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        config = self.base / "config"
        config.write_text("[user]\n name = 本地测试\n email = test@example.invalid\n", encoding="utf-8")
        env = patch.dict(os.environ, GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM="1")
        env.start()
        self.addCleanup(env.stop)
        self.a = self.base / "Windows 代码"
        self.b = self.base / "Mac"
        self.init(self.a, "origin.git")

    def init(self, p, remote):
        run(self.base, "init", "--bare", "-b", "main", remote)
        run(self.base, "clone", str(self.base / remote), str(p))

    def send(self, p):
        plan = preview(inspect(p), scan(p)[0])
        return publish(plan, scan(p)[0], "", "测试")

    def pair(self):
        (self.a / "a.txt").write_text("v1")
        self.send(self.a)
        run(self.base, "clone", "origin.git", str(self.b))

    def test_preview_and_sync(self):
        p = self.a
        (p / ".gitignore").write_text("ignore\nchild/\n")
        for name in ["ignore", "id_ed25519", "a.dll", ".env", "a.key", "a.txt", "-[x]' 空格"]:
            (p / name).write_text("abc")
        (p / "custom").write_text("-----BEGIN OPENSSH PRIVATE KEY-----")
        (p / "b.data").write_bytes(b"x\0y")
        with (p / "large").open("wb") as f:
            f.truncate(11 * 1024 * 1024)
        (p / "bin").mkdir()
        (p / "bin" / "test").write_text("test")
        self.init(p / "child", "child.git")
        repos, errors = scan(p)
        self.assertEqual((repos, errors), ([p, p / "child"], []))
        (p / "child" / "code.py").write_text("abc")
        self.send(p / "child")
        plan = preview(inspect(p), repos)
        self.assertEqual({n for n, _ in plan.changes}, {".gitignore", "a.txt", "-[x]' 空格"})
        self.assertEqual(len(plan.skipped), 7)
        self.assertFalse(run(p, "ls-files"))
        publish(plan, repos, "", "第一次")
        self.assertEqual(run(p, "ls-files", "-z").count("\0"), 3)
        self.assertFalse(run(p, "diff", "--cached", "--name-only"))
        run(self.base, "clone", "origin.git", str(self.b))
        (p / "a.txt").unlink()
        (p / "-[x]' 空格").write_text("更新", encoding="utf-8")
        self.send(p)
        self.assertIn("快进", pull(inspect(self.b), []))
        self.assertFalse((self.b / "a.txt").exists())
        self.assertEqual((self.b / "-[x]' 空格").read_text(encoding="utf-8"), "更新")
        self.assertEqual(pull(inspect(self.b), []), "已是最新")

    def test_changes_after_preview(self):
        self.pair()
        f = self.a / "a.txt"
        f.write_text("v2")
        plan = preview(inspect(self.a), [])
        f.write_text("v3")
        with self.assertRaises(Stop):
            publish(plan, [], "", "不要提交")
        f.write_text("v2")
        run(self.a, "add", "a.txt")
        with self.assertRaises(Stop):
            publish(plan, [], "", "不要提交")
        f.write_text("v3")
        with self.assertRaisesRegex(Stop, "部分暂存"):
            preview(inspect(self.a), [])
        self.assertEqual(run(self.a, "show", ":a.txt"), "v2")
        f.write_text("v2")
        self.send(self.a)
        self.assertFalse(run(self.a, "status", "--porcelain"))
        (self.a / "secret.pem").write_text("dummy")
        run(self.a, "add", "secret.pem")
        with self.assertRaisesRegex(Stop, "排除项"):
            preview(inspect(self.a), [])

    def test_dirty_and_diverged(self):
        self.pair()
        (self.a / "a.txt").write_text("v2")
        self.send(self.a)
        (self.b / "new").write_text("local")
        with self.assertRaisesRegex(Stop, "未提交"):
            pull(inspect(self.b), [])
        run(self.b, "add", "new")
        run(self.b, "commit", "-m", "local")
        with self.assertRaisesRegex(Stop, "分叉"):
            pull(inspect(self.b), [])
        with self.assertRaisesRegex(Stop, "未整合"):
            preview(inspect(self.b), [])
        self.assertEqual((self.b / "a.txt").read_text(), "v1")

    def test_ignored_collision(self):
        self.pair()
        (self.b / ".git/info/exclude").write_text("cache\n")
        (self.b / "cache").write_text("local")
        (self.a / "cache").write_text("server")
        self.send(self.a)
        with self.assertRaises(Stop):
            pull(inspect(self.b), [])
        self.assertEqual((self.b / "cache").read_text(), "local")

    def test_nested_overlap(self):
        self.pair()
        self.init(self.b / "sub", "sub.git")
        (self.b / ".git/info/exclude").write_text("sub/\n")
        (self.a / "sub").mkdir()
        (self.a / "sub" / "x").write_text("server")
        self.send(self.a)
        with self.assertRaisesRegex(Stop, "重叠"):
            pull(inspect(self.b), scan(self.b)[0])
        self.assertFalse((self.b / "sub" / "x").exists())

    def test_manifest_roundtrip_and_links(self):
        self.pair()
        root = self.base / "新 Mac"
        root.mkdir()
        self.init(self.a / "子项目", "child.git")
        (self.a / "子项目" / "source").write_text("abc")
        self.send(self.a / "子项目")
        for p, remote in [(self.a, "origin.git"), (self.a / "子项目", "child.git")]:
            run(p, "remote", "set-url", "origin", "git@example.invalid:team/" + remote)
        data = json.loads(manifest.export(self.a, [inspect(p) for p in scan(self.a)[0]]))
        self.assertNotIn(str(self.base), json.dumps(data))
        run(self.base, "config", "--global", "url." + self.base.as_posix() + "/.insteadOf",
            "git@example.invalid:team/")
        out = {}
        manifest.restore(root, data, "", out.__setitem__)
        self.assertEqual(list(out.values()), ["克隆完成", "克隆完成"])
        self.assertEqual((root / "子项目" / "source").read_text(), "abc")
        manifest.restore(root, data, "", out.__setitem__)
        self.assertTrue(all("已有" in v for v in out.values()))
        if os.name != "nt":
            (root / "link").symlink_to(self.base, target_is_directory=True)
            manifest.restore(root, [dict(data[0], path="link/out")], "", out.__setitem__)
            self.assertIsInstance(out[root / "link/out"], Stop)
            self.assertFalse((self.base / "out").exists())
        dest = self.base / "非空"
        dest.mkdir()
        (dest / "keep").touch()
        manifest.restore(dest, data, "", out.__setitem__)
        self.assertIsInstance(out[dest], Stop)
        self.assertFalse((dest / "子项目").exists())

    def test_reject_bad_manifest(self):
        safe = dict(path="a", branch="main", url="git@example.invalid:org/repo.git")
        for path in ["..", "x/../a", "C:/tmp", "x\\..", ".Git", "x/./y", "/home", "aux"]:
            with self.assertRaises(Stop, msg=path):
                manifest.validate([dict(safe, path=path)])
        for url in ["file:///tmp", "https://a:b@host/p", "ext::sh", "-oProgram:foo", "C:/x"]:
            with self.assertRaises(Stop, msg=url):
                manifest.validate([dict(safe, url=url)])
        with self.assertRaises(Stop):
            manifest.validate([safe, dict(safe, path="A")])

    def test_branch_and_isolation(self):
        self.pair()
        run(self.a, "branch", "-m", "work")
        self.assertEqual(inspect(self.a).target, "main")
        (self.a / "a.txt").write_text("new")
        self.send(self.a)
        self.assertIn("快进", pull(inspect(self.b), []))
        work = self.base / "worktree"
        run(self.a, "worktree", "add", "-b", "other", str(work))
        run(self.b, "checkout", "--detach")
        empty = self.base / "no-remote"
        run(self.base, "init", str(empty))
        out = {}
        batch([self.a, self.b, empty, work], inspect, out.__setitem__)
        self.assertEqual(out[self.a].branch, "work")
        for p in [self.b, empty, work]:
            self.assertIsInstance(out[p], Stop)
        nested = self.a / "stale"
        nested.mkdir()
        with self.assertRaises(Stop):
            inspect(nested)

    @unittest.skipIf(os.name == "nt", "POSIX 测试钩子")
    def test_rejected_push_and_failed_commit(self):
        self.pair()
        (self.a / "b").write_text("local")
        hook = self.a / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        with self.assertRaisesRegex(Stop, "commit"):
            self.send(self.a)
        self.assertFalse(run(self.a, "diff", "--cached", "--name-only"))
        hook.unlink()
        hook = self.base / "origin.git/hooks/pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        with self.assertRaisesRegex(Stop, "已保留"):
            self.send(self.a)
        self.assertEqual(run(self.a, "show", "HEAD:b"), "local")
        self.assertEqual(preview(inspect(self.a), []).ahead, 1)

    def test_key_and_timeout(self):
        import shlex
        import subprocess
        key = self.base / "工作 ' space"
        key.touch()
        old = os.environ.get("GIT_SSH_COMMAND")
        with patch("relay.subprocess.run", return_value=subprocess.CompletedProcess([], 0, b"")) as proc:
            run(self.a, "version", key=str(key))
            ssh = proc.call_args.kwargs["env"]["GIT_SSH_COMMAND"]
            self.assertEqual(shlex.split(ssh)[-1], key.as_posix())
            self.assertIn("BatchMode=yes", ssh)
        self.assertEqual(os.environ.get("GIT_SSH_COMMAND"), old)
        with patch("relay.subprocess.run", side_effect=subprocess.TimeoutExpired("git", 1)):
            with self.assertRaisesRegex(Stop, "超时"):
                run(self.a, "version")

    def test_remote_changed(self):
        self.pair()
        (self.a / "a.txt").write_text("Win")
        plan = preview(inspect(self.a), [])
        (self.b / "a.txt").write_text("Mac")
        self.send(self.b)
        with self.assertRaisesRegex(Stop, "远端已更新"):
            publish(plan, [], "", "cancel")
        self.assertEqual(inspect(self.a).head, plan.repo.head)
        run(self.a, "remote", "set-url", "--push", "origin", "other")
        with self.assertRaisesRegex(Stop, "推拉地址"):
            inspect(self.a)

    def test_submodule_and_excluded_paths(self):
        self.pair()
        run(self.b, "-c", "protocol.file.allow=always", "submodule", "add",
            str(self.base / "origin.git"), "module")
        self.assertIn(self.b / "module", scan(self.b)[0])
        with self.assertRaisesRegex(Stop, "子模块"):
            inspect(self.b / "module")
        with self.assertRaisesRegex(Stop, "重叠"):
            preview(inspect(self.b), scan(self.b)[0])
        (self.a / ".gitignore").write_text("a.txt\n")
        (self.a / "a.txt").write_text("changed")
        plan = preview(inspect(self.a), [])
        self.assertIn(("a.txt", "Git 忽略"), plan.skipped)
        publish(plan, [], "", "ignore")
        self.assertEqual(run(self.a, "show", "HEAD:a.txt"), "v1")
        self.assertEqual((self.a / "a.txt").read_text(), "changed")

    def test_dirty_worktree_does_not_affect_parent(self):
        self.pair()
        work = self.b / "scratch" / "wt [测试]"
        run(self.b, "worktree", "add", "-b", "experiment", str(work))
        (work / "a.txt").write_text("staged")
        run(work, "add", "a.txt")
        (work / "a.txt").write_text("draft")
        (work / "untracked").write_text("local")
        nested = work / "nested"
        self.init(nested, "hidden.git")
        self.assertEqual(scan(self.b), ([self.b], []))
        self.assertEqual(scan(work)[0], [])
        self.assertEqual(scan(nested)[0], [])
        with self.assertRaises(Stop):
            inspect(nested)
        head = run(work, "rev-parse", "HEAD")
        index = run(work, "write-tree")
        (self.a / "a.txt").write_text("from Win")
        self.send(self.a)
        self.assertIn("快进", pull(inspect(self.b), scan(self.b)[0]))
        normal = work.parent / "wt [测试]2"
        normal.mkdir()
        (normal / "code").write_text("share")
        with self.assertRaisesRegex(Stop, "未提交"):
            pull(inspect(self.b), [])
        plan = preview(inspect(self.b), [])
        self.assertEqual(plan.changes, (("scratch/wt [测试]2/code", "新增"),))
        self.assertFalse(plan.skipped)
        (work / "untracked").write_text("another edit")
        publish(plan, [], "", "正常提交")
        self.assertEqual(run(self.b, "ls-tree", "-r", "--name-only", "-z", "HEAD"),
                         "a.txt\0scratch/wt [测试]2/code\0")
        self.assertEqual(run(work, "rev-parse", "HEAD"), head)
        self.assertEqual(run(work, "write-tree"), index)
        self.assertEqual((work / "a.txt").read_text(), "draft")
        self.assertEqual((work / "untracked").read_text(), "another edit")
        self.assertFalse((self.b / ".gitignore").exists())

    def test_late_foreign_worktree_and_restore(self):
        self.pair()
        cached = scan(self.b)[0]
        work = self.b / "tmp" / "wt"
        run(self.a, "worktree", "add", "--detach", str(work))
        (work / "note").write_text("local")
        self.assertEqual(pull(inspect(self.b), cached), "已是最新")
        self.assertFalse(preview(inspect(self.b), cached).skipped)
        out = {}
        entry = dict(path="tmp/wt/deeper/new", url="git@example.invalid:team/repo.git", branch="main")
        manifest.restore(self.b, [entry], "", out.__setitem__)
        self.assertIn("工作树", str(out[work / "deeper/new"]))
        self.assertFalse((work / "deeper").exists())
        (self.b / ".git/info/exclude").write_text("tmp/\n")
        remote = self.a / "tmp" / "wt"
        remote.mkdir(parents=True)
        (remote / "incoming").write_text("new")
        self.send(self.a)
        with self.assertRaisesRegex(Stop, "工作树|重叠"):
            pull(inspect(self.b), cached)
        self.assertFalse((work / "incoming").exists())
        self.assertEqual((work / "note").read_text(), "local")

    def test_worktree_overlaps_staged_deletion(self):
        self.pair()
        path = self.b / "overlap"
        path.mkdir()
        (path / "file").write_text("parent")
        run(self.b, "add", "overlap")
        run(self.b, "commit", "-m", "parent")
        run(self.b, "rm", "-r", "overlap")
        run(self.a, "worktree", "add", "--detach", str(path))
        hidden = []
        repos, errors = scan(self.b, worktrees=hidden)
        self.assertEqual((repos, hidden, errors), ([self.b], [path], []))
        staged = run(self.b, "write-tree")
        with self.assertRaisesRegex(Stop, "工作树|重叠"):
            preview(inspect(self.b), repos + hidden)
        self.assertEqual(run(self.b, "write-tree"), staged)
        self.assertTrue((path / "a.txt").exists())
