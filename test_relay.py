import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import manifest
from relay import NoRemote, Stop, batch, inspect, preview, preview_snapshot, publish, pull, run, save_snapshot, scan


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

    def test_inspect_merged_config_and_remote_guards(self):
        p = self.a
        self.assertFalse(inspect(p).head)
        run(p, "config", "branch.main.remote", "origin")
        run(p, "config", "branch.main.merge", "refs/heads/team/dev")
        run(p, "remote", "set-url", "origin", "alias:project")
        run(p, "config", "url.https://example.invalid/.insteadOf", "alias:")
        repo = inspect(p)
        self.assertEqual((repo.target, repo.url), ("team/dev", "https://example.invalid/project"))
        run(p, "config", "remote.origin.mirror", "yes")
        with self.assertRaisesRegex(Stop, "镜像"):
            inspect(p)
        run(p, "config", "remote.origin.mirror", "false")
        self.assertEqual(inspect(p), repo)
        run(p, "config", "--add", "branch.main.merge", "refs/heads/other")
        with self.assertRaisesRegex(Stop, "上游"):
            inspect(p)
        run(p, "config", "--replace-all", "branch.main.merge", "refs/heads/team/dev")
        run(p, "config", "url.https://push.invalid/.pushInsteadOf", "alias:")
        with self.assertRaisesRegex(Stop, "推拉地址"):
            inspect(p)
        run(p, "config", "--unset", "url.https://push.invalid/.pushInsteadOf")
        run(p, "remote", "set-url", "--add", "origin", "alias:other")
        with self.assertRaisesRegex(Stop, "多地址"):
            inspect(p)

    def test_inspect_fast_path_skips_git_and_falls_back_on_complex_config(self):
        p = self.a
        # 常规快路径覆盖 Windows 与 macOS；含转义反斜杠的本地路径见下一个测试。
        run(p, "remote", "set-url", "origin", "git@github.com:alice/fast.git")
        with patch("relay.run", wraps=run) as calls:
            unborn = inspect(p)
        self.assertEqual(calls.call_count, 0)
        self.assertEqual((unborn.branch, unborn.remote, unborn.target, unborn.url, unborn.head),
                         ("main", "origin", "main", "git@github.com:alice/fast.git", ""))

        # loose ref 提交
        (p / "hello.txt").write_text("hi")
        run(p, "add", "hello.txt")
        run(p, "commit", "-m", "init")
        expected_head = run(p, "rev-parse", "HEAD")
        with patch("relay.run", wraps=run) as calls:
            repo = inspect(p)
        self.assertEqual(calls.call_count, 0)
        self.assertEqual(repo.head, expected_head)

        # packed-refs 提交
        run(p, "pack-refs", "--all")
        loose = p / ".git" / "refs" / "heads" / "main"
        if loose.exists():
            loose.unlink()
        with patch("relay.run", wraps=run) as calls:
            packed = inspect(p)
        self.assertEqual(calls.call_count, 0)
        self.assertEqual(packed, repo)

        # 游离 HEAD 直接在快路径抛出
        run(p, "checkout", "--detach", expected_head)
        with patch("relay.run", wraps=run) as calls:
            with self.assertRaisesRegex(Stop, "游离 HEAD"):
                inspect(p)
        self.assertEqual(calls.call_count, 0)
        run(p, "checkout", "main")

        # 无远端仓库零子进程抛 NoRemote / 返回 pending_url
        bare_local = self.base / "no-remote"
        bare_local.mkdir()
        run(bare_local, "init", "-b", "main")
        with patch("relay.run", wraps=run) as calls:
            with self.assertRaises(NoRemote):
                inspect(bare_local)
        self.assertEqual(calls.call_count, 0)
        with patch("relay.run", wraps=run) as calls:
            pending = inspect(bare_local, pending_url="git@github.com:alice/new.git")
        self.assertEqual(calls.call_count, 0)
        self.assertEqual(pending.url, "git@github.com:alice/new.git")

        # local insteadOf、pushurl、mirror、多 url、includeIf、GIT_CONFIG_COUNT 均回退原生 git
        run(p, "remote", "set-url", "origin", "alias:proj")
        run(p, "config", "url.https://example.invalid/.insteadOf", "alias:")
        with patch("relay.run", wraps=run) as calls:
            fallback = inspect(p)
        self.assertGreater(calls.call_count, 0)
        self.assertEqual(fallback.url, "https://example.invalid/proj")
        run(p, "config", "--remove-section", "url.https://example.invalid/")
        run(p, "remote", "set-url", "origin", repo.url)

        extra_cfg = self.base / "extra.gitconfig"
        extra_cfg.write_text("[user]\n name = x\n", encoding="utf-8")
        global_cfg = Path(os.environ["GIT_CONFIG_GLOBAL"])
        old_global = global_cfg.read_text(encoding="utf-8")
        try:
            global_cfg.write_text(
                old_global + f'[includeIf "gitdir:{p.as_posix()}/"]\n path = {extra_cfg.as_posix()}\n',
                encoding="utf-8",
            )
            with patch("relay.run", wraps=run) as calls:
                self.assertEqual(inspect(p), repo)
            self.assertGreater(calls.call_count, 0)
        finally:
            global_cfg.write_text(old_global, encoding="utf-8")

        with patch.dict(os.environ, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.bare", GIT_CONFIG_VALUE_0="false"):
            with patch("relay.run", wraps=run) as calls:
                self.assertEqual(inspect(p), repo)
            self.assertGreater(calls.call_count, 0)

        run(p, "config", "remote.origin.pushurl", "https://push.invalid/proj")
        with patch("relay.run", wraps=run) as calls:
            with self.assertRaisesRegex(Stop, "推拉地址"):
                inspect(p)
        self.assertGreater(calls.call_count, 0)
        run(p, "config", "--unset", "remote.origin.pushurl")

    def test_inspect_fast_path_decodes_windows_escaped_local_urls(self):
        p = self.a
        cfg = p / ".git" / "config"
        original = cfg.read_text(encoding="utf-8")
        self.addCleanup(cfg.write_text, original, encoding="utf-8")
        url_line = next(line for line in original.splitlines()
                        if line.strip().startswith("url = "))
        for raw, expected in (
            ('url = C:\\\\Users\\\\tester\\\\本地 仓库', "C:\\Users\\tester\\本地 仓库"),
            ('url = "C:\\\\Users\\\\tester\\\\repo"', "C:\\Users\\tester\\repo"),
        ):
            with self.subTest(raw=raw):
                cfg.write_text(original.replace(url_line, "\t" + raw), encoding="utf-8")
                with patch("relay.run", wraps=run) as calls:
                    repo = inspect(p)
                self.assertEqual(calls.call_count, 0)
                self.assertEqual(repo.url, expected)
        # 未知转义仍保守回退原生 git，不会把无法解析的值交给快路径。
        cfg.write_text(original.replace(
            url_line, "\turl = C:\\Users\\bad\\x"), encoding="utf-8")
        with self.assertRaisesRegex(Stop, "Git rev-parse 失败"):
            inspect(p)

    def test_clean_preview_uses_live_remote_without_copying_index(self):
        self.pair()
        (self.a / "remote").write_text("from peer")
        self.send(self.a)
        repo = inspect(self.b)
        with patch("relay.run", wraps=run) as calls:
            plan = preview(repo, [], sync=True)
        commands = [c.args[1] for c in calls.call_args_list]
        self.assertEqual(commands.count("fetch"), 1)
        self.assertNotIn("read-tree", commands)
        self.assertEqual(plan.tree, plan.staged)
        self.assertEqual(plan.behind, 1)
        (self.b / "late").write_text("after preview")
        with self.assertRaisesRegex(Stop, "预览后"):
            publish(plan, [], "", "sync", sync=True)
        self.assertEqual(inspect(self.b), repo)
        self.assertFalse((self.b / "remote").exists())

    def test_batch_limit_and_parent_order(self):
        siblings = [self.a / str(i) for i in range(9)]
        for reverse in (False, True):
            finished = {}
            gate = threading.Barrier(8, timeout=10)
            threads = set()
            def action(path):
                if path == self.a:
                    return len(finished)
                threads.add(threading.get_ident())
                if path in siblings[:8]:
                    gate.wait()
                if path == siblings[0]:
                    raise Stop("单仓失败")
                return self.a in finished
            batch([self.a, *siblings], action, finished.__setitem__, reverse=reverse)
            self.assertEqual(len(threads), 8)
            self.assertEqual(finished[self.a], len(siblings) if reverse else 0)
            self.assertIsInstance(finished[siblings[0]], Stop)
            for p in siblings[1:]:
                self.assertIs(finished[p], not reverse)

    def test_batch_dag_does_not_block_unrelated_depths(self):
        shallow = self.a / "shallow"
        deep = self.a / "group" / "nested" / "deep"
        started = set()
        gate = threading.Barrier(2, timeout=5)

        def action(path):
            started.add(path)
            if path in (shallow, deep):
                gate.wait()
            return "ok"

        done = {}
        batch([shallow, deep], action, done.__setitem__, reverse=True, workers=2)
        self.assertEqual(done, {shallow: "ok", deep: "ok"})
        self.assertEqual(started, {shallow, deep})

    def test_large_merge_result_stops_push(self):
        (self.a / "text").write_text("base\n")
        self.send(self.a)
        run(self.base, "clone", "origin.git", str(self.b))
        chunk = "x" * (6 * 1024 * 1024) + "\n"
        (self.a / "text").write_text(chunk + "base\n")
        self.send(self.a)
        (self.b / "text").write_text("base\n" + chunk)
        run(self.b, "commit", "-am", "本地")
        plan = preview(inspect(self.b), [], sync=True, take_snapshot=False)
        with self.assertRaisesRegex(Stop, "推送前复核") as error:
            publish(plan, [], "", "", sync=True, take_snapshot=False)
        head = inspect(self.b).head
        self.assertIn(head, str(error.exception))
        self.assertEqual(run(self.b, "rev-parse", "HEAD^1"), plan.repo.head)
        self.assertEqual(run(self.b, "rev-parse", "HEAD^2"), plan.upstream)
        self.assertEqual(run(self.base / "origin.git", "rev-parse", "main"), plan.upstream)

    def test_sync_both_directions(self):
        self.pair()
        (self.a / "remote").write_text("new")
        self.send(self.a)
        plan = preview(inspect(self.b), [], sync=True)
        self.assertEqual((plan.ahead, plan.behind), (0, 1))
        def no_push(path, *args, **kwargs):
            self.assertNotEqual(args[0], "push")
            return run(path, *args, **kwargs)
        with patch("relay.run", side_effect=no_push):
            self.assertIn("快进", publish(plan, [], "", "同步", sync=True))
        (self.a / "remote").write_text("changed")
        self.send(self.a)
        (self.b / "draft").write_text("local")
        (self.b / ".env").write_text("secret")
        plan = preview(inspect(self.b), [], sync=True)
        result = publish(plan, [], "", "同步本地", sync=True)
        self.assertIn("已合并", result)
        self.assertIn("已同步并核对", result)
        origin = self.base / "origin.git"
        self.assertEqual(run(origin, "show", "HEAD:draft"), "local")
        self.assertEqual(run(origin, "show", "HEAD:remote"), "changed")
        self.assertEqual(run(origin, "rev-parse", "HEAD"), inspect(self.b).head)
        self.assertFalse(run(origin, "ls-tree", "HEAD", ".env"))
        plan = preview(inspect(self.b), [], sync=True)
        self.assertEqual((plan.ahead, plan.behind, plan.changes), (0, 0, ()))
        self.assertEqual(publish(plan, [], "", "同步", sync=True), "已是最新")

    def test_sync_preview_races_and_rejection(self):
        self.pair()
        before = inspect(self.b)
        (self.b / "local").write_text("before")
        plan = preview(before, [], sync=True)
        (self.b / "local").write_text("later")
        with self.assertRaisesRegex(Stop, "预览后"):
            publish(plan, [], "", "同步", sync=True)
        (self.a / "remote").write_text("other")
        self.send(self.a)
        with self.assertRaisesRegex(Stop, "远端已更新"):
            publish(plan, [], "", "同步", sync=True)
        self.assertEqual(inspect(self.b), before)
        plan = preview(before, [], sync=True)
        def reject(path, *args, **kwargs):
            if args[0] == "push":
                raise Stop("拒绝推送")
            return run(path, *args, **kwargs)
        with patch("relay.run", side_effect=reject), self.assertRaisesRegex(Stop, "已保留.*拒绝推送"):
            publish(plan, [], "", "同步", sync=True)
        head = inspect(self.b).head
        self.assertEqual(run(self.b, "show", "HEAD:local"), "later")
        retry = preview(inspect(self.b), [], sync=True)
        self.assertEqual((retry.ahead, retry.behind), (2, 0))
        publish(retry, [], "", "同步", sync=True)
        self.assertEqual(run(self.base / "origin.git", "rev-parse", "HEAD"), head)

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
        skipped = dict(plan.skipped)
        self.assertEqual(len(skipped), 9)
        self.assertEqual(skipped["ignore"], "Git 忽略")
        self.assertEqual(skipped["bin/"], "构建产物或压缩包")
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

    def test_image_push_and_pull_snapshot(self):
        name = "ds-harness-remote-main/apps/android/assets/splash-brand-dark.png"
        icon = self.a / name
        icon.parent.mkdir(parents=True)
        png = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR"
        icon.write_bytes(png)
        run(self.a, "add", name)
        (self.a / "landing.WEBP").write_bytes(b"RIFF\x10\0\0\0WEBP")
        (self.a / ".git/info/exclude").write_text("ignored.png\n")
        (self.a / "ignored.png").write_bytes(png)
        (self.a / "font.otf").write_bytes(b"OTTO\0")
        (self.a / "secret.png").write_bytes(png + b"-----BEGIN OPENSSH PRIVATE KEY-----")
        plan = preview(inspect(self.a), [])
        self.assertEqual(dict(plan.changes), {name: "新增", "landing.WEBP": "新增"})
        self.assertEqual(dict(plan.skipped), {
            "font.otf": "疑似二进制", "secret.png": "私钥内容", "ignored.png": "Git 忽略"})
        publish(plan, [], "", "图片资源")
        run(self.base, "clone", "origin.git", str(self.b))
        self.assertEqual((self.b / name).read_bytes(), png)
        (self.b / name).write_bytes(png + b"updated")
        self.assertIn("本地快照", pull(inspect(self.b), []))
        self.assertEqual(run(self.b, "rev-parse", "HEAD:" + name), run(self.b, "hash-object", name))
        (self.b / name).unlink()
        self.assertEqual(dict(preview(inspect(self.b), []).changes), {name: "删除"})

    def test_image_size_limit(self):
        from relay import reason
        limit = 10 * 1024 * 1024
        image = self.a / "icon.PNG"
        with image.open("wb") as stream:
            stream.write(b"\x89PNG\r\n\x1a\n")
            stream.truncate(limit)
        self.assertEqual(reason(self.a, image.name, False, ""), "")
        self.assertIn("密钥", reason(self.a, image.name, False, str(image)))
        with image.open("ab") as stream:
            stream.write(b"x")
        self.assertEqual(reason(self.a, image.name, False, ""), "超过 10 MiB")

    def test_size_limit_and_image_filters(self):
        from relay import reason
        limit = 10 * 1024 * 1024
        exact = self.a / "exact.txt"
        with exact.open("wb") as stream:
            stream.write(b"a" * 8192)
            stream.truncate(limit)
        self.assertEqual(reason(self.a, exact.name, False, ""), "")
        with exact.open("ab") as stream:
            stream.write(b"x")
        self.assertEqual(reason(self.a, exact.name, False, ""), "超过 10 MiB")
        exact.unlink()

        binary_png = self.a / "二进制.PNG"
        binary_png.write_bytes(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR")
        self.assertEqual(reason(self.a, binary_png.name, False, ""), "")
        self.assertIn("密钥", reason(self.a, binary_png.name, False, str(binary_png)))
        binary_png.write_bytes(binary_png.read_bytes() + b"-----BEGIN OPENSSH PRIVATE KEY-----")
        self.assertEqual(reason(self.a, binary_png.name, False, ""), "私钥内容")
        binary_png.unlink()

        build_png = self.a / "build" / "图标.webp"
        build_png.parent.mkdir()
        build_png.write_bytes(b"RIFF\0\0\0\0WEBP")
        self.assertEqual(reason(self.a, "build/图标.webp", False, ""), "构建产物或压缩包")
        run(self.a, "add", "build/图标.webp")
        staged_tree = run(self.a, "write-tree")
        with self.assertRaisesRegex(Stop, "排除项"):
            preview_snapshot(inspect(self.a), [])
        self.assertEqual(run(self.a, "write-tree"), staged_tree)
        self.assertEqual(run(self.a, "rev-parse", ":build/图标.webp"),
                         run(self.a, "hash-object", "build/图标.webp"))
        run(self.a, "reset", "--", "build/图标.webp")

        (self.a / "a.txt").write_text("v2")
        self.send(self.a)
        before = inspect(self.a).head
        (self.a / "a.txt").write_text("partial")
        run(self.a, "add", "a.txt")
        (self.a / "a.txt").write_text("partial-more")
        staged_tree = run(self.a, "write-tree")
        with self.assertRaisesRegex(Stop, "部分暂存"):
            preview_snapshot(inspect(self.a), [])
        with self.assertRaisesRegex(Stop, "部分暂存"):
            preview(inspect(self.a), [])
        self.assertEqual(run(self.a, "write-tree"), staged_tree)
        self.assertEqual(inspect(self.a).head, before)
        self.assertEqual(run(self.a, "show", ":a.txt"), "partial")

    def test_preview_lists_omitted_ignored_and_build_paths(self):
        self.pair()
        (self.a / "docs").mkdir()
        (self.a / "docs" / "base.txt").write_text("base")
        self.send(self.a)
        (self.a / ".gitignore").write_text("ignored.txt\nlogs/\nchild/\n")
        (self.a / "ignored.txt").write_text("secret")
        (self.a / "logs").mkdir()
        (self.a / "logs" / "a.log").write_text("log")
        (self.a / "build").mkdir()
        (self.a / "build" / "out.txt").write_text("out")
        (self.a / "new.txt").write_text("normal")
        (self.a / "docs" / "new.txt").write_text("normal")
        self.init(self.a / "child", "child.git")
        plan = preview(inspect(self.a), scan(self.a)[0])
        skipped = dict(plan.skipped)
        self.assertIn(("ignored.txt", "Git 忽略"), plan.skipped)
        self.assertIn(("logs/", "Git 忽略"), plan.skipped)
        self.assertIn(("build/", "构建产物或压缩包"), plan.skipped)
        self.assertNotIn("child/", skipped)
        self.assertEqual(set(dict(plan.changes)), {".gitignore", "new.txt", "docs/new.txt"})
        self.assertEqual(plan.changes, tuple(sorted(plan.changes)))

    def test_code_new_top_level_directories(self):
        self.pair()
        (self.b / "已有 [a]").mkdir()
        (self.b / "已有 [a]/old").write_text("tracked")
        self.send(self.b)
        url = "https://github.com/lidefender/code.git"
        run(self.b, "remote", "set-url", "origin", url)
        def local(path, *args, **kwargs):
            if args[0] in ("ls-remote", "fetch", "push"):
                args = ("-c", f"url.{(self.base / 'origin.git').as_posix()}.insteadOf={url}", *args)
            return run(path, *args, **kwargs)
        original = inspect(self.b)
        new = self.b / "新项目"
        new.mkdir()
        (new / "source.py").write_text("keep local")
        (self.b / "已有 [a]/new").write_text("allowed")
        (self.b / "note").write_text("allowed")
        with patch("relay.run", side_effect=local):
            plan = preview(original, [])
            self.assertEqual(set(dict(plan.changes)), {"已有 [a]/new", "note"})
            self.assertIn("新项目/", dict(plan.skipped))
            (self.b / "新忽略").mkdir()
            (self.b / "新忽略" / "inside.txt").write_text("ignored")
            (self.b / "build").mkdir()
            (self.b / "build" / "out.txt").write_text("build")
            (self.b / ".git/info/exclude").write_text("新忽略/\n", encoding="utf-8")
            plan = preview(original, [])
            self.assertIn(("新忽略/", "Git 忽略"), plan.skipped)
            self.assertIn(("build/", "构建产物或压缩包"), plan.skipped)
            self.assertNotIn(("新忽略/inside.txt", "Git 忽略"), plan.skipped)
            publish(plan, [], "", "root")
            self.assertFalse(run(self.base / "origin.git", "ls-tree", "main", "新项目"))
            repo = inspect(self.b)
            late = self.b / "late"
            late.mkdir()
            (late / "file").write_text("not tracked")
            (self.b / "note").write_text("snapshot")
            self.assertIn("快照", pull(repo, []))
            self.assertFalse(run(self.b, "ls-files", "late", "新项目"))
            self.assertEqual(run(self.b, "show", "HEAD:note"), "snapshot")
            (self.b / ".git/info/exclude").write_text("/late/\n")
            run(self.b, "add", "-f", "late/file")
            before = run(self.b, "write-tree")
            with self.assertRaisesRegex(Stop, "新顶层目录"):
                preview(inspect(self.b), [])
            with self.assertRaisesRegex(Stop, "新顶层目录"):
                pull(inspect(self.b), [])
            self.assertEqual(run(self.b, "write-tree"), before)
            self.assertEqual((late / "file").read_text(), "not tracked")

    def test_code_scope_and_replaced_file(self):
        self.pair()
        from relay import snapshot
        file = self.b / "a.txt"
        file.unlink()
        file.mkdir()
        (file / "project").write_text("child")
        for owner in ["Lidefender", "other"]:
            run(self.b, "remote", "set-url", "origin", f"git@github.com:{owner}/code.git")
            plan = snapshot(inspect(self.b), [], "", self.base / owner, "", 0)
            if owner == "other":
                self.assertIn("a.txt/project", dict(plan.changes))
            else:
                self.assertFalse(plan.changes)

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
        original = inspect(self.b).head
        (self.a / "a.txt").write_text("v2")
        self.send(self.a)
        target = inspect(self.a).head
        (self.b / "暂存.txt").write_text("staged")
        run(self.b, "add", "暂存.txt")
        (self.b / "new").write_text("local")
        (self.b / ".env").write_text("excluded")
        (self.b / "output.dll").write_bytes(b"binary")
        status = pull(inspect(self.b), [])
        self.assertIn("合并", status)
        snapshot = run(self.b, "rev-parse", "HEAD^1")
        self.assertIn(snapshot[:8], status)
        self.assertEqual(run(self.b, "rev-parse", "HEAD^1^"), original)
        self.assertEqual(run(self.b, "rev-parse", "HEAD^2"), target)
        self.assertEqual(run(self.b, "show", "HEAD^1:new"), "local")
        self.assertEqual(run(self.b, "show", "HEAD^1:暂存.txt"), "staged")
        self.assertFalse(run(self.b, "ls-files", ".env", "output.dll"))
        self.assertTrue((self.b / ".env").exists())
        self.assertEqual((self.b / "a.txt").read_text(), "v2")
        self.assertEqual(run(self.base / "origin.git", "rev-parse", "HEAD"), target)
        self.assertEqual(preview(inspect(self.b), []).ahead, 2)
        before = inspect(self.b).head
        self.assertIn("领先", pull(inspect(self.b), []))
        self.assertEqual(inspect(self.b).head, before)

    def test_snapshot_before_fetch_failure_and_retry(self):
        self.pair()
        (self.b / "a.txt").unlink()
        (self.b / "local").write_text("draft")
        def offline(repo, key):
            self.assertEqual(repo.head, run(self.b, "rev-parse", "HEAD"))
            self.assertEqual(run(self.b, "show", "HEAD:local"), "draft")
            self.assertFalse(run(self.b, "ls-files", "a.txt"))
            raise Stop("网络中断")
        with patch("relay.fetch", side_effect=offline), self.assertRaisesRegex(Stop, "网络中断") as error:
            pull(inspect(self.b), [])
        saved = inspect(self.b)
        self.assertIn(saved.head[:8], str(error.exception))
        self.assertIn("领先", pull(saved, []))
        self.assertEqual(saved, inspect(self.b))

    def test_existing_divergence_no_extra_snapshot(self):
        self.pair()
        (self.b / "local").write_text("already committed")
        run(self.b, "add", "local")
        run(self.b, "commit", "-m", "local")
        before = inspect(self.b).head
        (self.a / "remote").write_text("incoming")
        self.send(self.a)
        with self.assertRaisesRegex(Stop, "未整合"):
            preview(inspect(self.b), [])
        self.assertIn("合并", pull(inspect(self.b), []))
        self.assertEqual(run(self.b, "rev-parse", "HEAD^1"), before)
        self.assertEqual(run(self.b, "rev-parse", "HEAD^2"), inspect(self.a).head)

    def test_partial_staging_blocks_pull(self):
        self.pair()
        before = inspect(self.b)
        (self.b / "a.txt").write_text("staged")
        run(self.b, "add", "a.txt")
        (self.b / "a.txt").write_text("more edits")
        with patch("relay.fetch") as fetch, self.assertRaisesRegex(Stop, "部分暂存"):
            pull(before, [])
        fetch.assert_not_called()
        self.assertEqual(inspect(self.b), before)
        self.assertEqual(run(self.b, "show", ":a.txt"), "staged")
        self.assertEqual((self.b / "a.txt").read_text(), "more edits")

    def test_conflict_pauses_only_one(self):
        self.pair()
        (self.a / "a.txt").write_text("from upstream")
        self.send(self.a)
        (self.b / "a.txt").write_text("my work")
        other = self.base / "other"
        self.init(other, "other.git")
        (other / "first").write_text("first")
        self.send(other)
        clone = self.base / "valid"
        run(self.base, "clone", "other.git", str(clone))
        (other / "second").write_text("second")
        self.send(other)
        results = {}
        batch([self.b, clone], lambda p: pull(inspect(p), []), results.__setitem__)
        self.assertIn("快进", results[clone])
        self.assertEqual((clone / "second").read_text(), "second")
        self.assertIsInstance(results[self.b], Stop)
        self.assertIn("合并冲突", str(results[self.b]))
        self.assertIn("a.txt", str(results[self.b]))
        self.assertEqual(run(self.b, "rev-parse", "MERGE_HEAD"), inspect(self.a).head)
        snapshot = run(self.b, "rev-parse", "HEAD")
        self.assertIn(snapshot[:8], str(results[self.b]))
        self.assertEqual(run(self.b, "show", "HEAD:a.txt"), "my work")
        self.assertEqual(run(self.b, "show", ":3:a.txt"), "from upstream")
        with self.assertRaisesRegex(Stop, "a.txt"):
            inspect(self.b)
        (self.b / "a.txt").write_text("resolved")
        run(self.b, "add", "a.txt")
        with self.assertRaisesRegex(Stop, "待提交"):
            inspect(self.b)
        run(self.b, "commit", "--no-edit")
        self.assertIn("领先", pull(inspect(self.b), []))
        self.assertEqual(run(self.b, "rev-parse", "HEAD^1"), snapshot)

    def test_new_staged_change_during_fetch(self):
        self.pair()
        (self.a / "remote").write_text("remote")
        self.send(self.a)
        (self.b / "local").write_text("draft")
        from relay import fetch
        def change(repo, key):
            target = fetch(repo, key)
            (self.b / "later").write_text("later")
            run(self.b, "add", "later")
            return target
        with patch("relay.fetch", side_effect=change), self.assertRaisesRegex(Stop, "变化"):
            pull(inspect(self.b), [])
        self.assertEqual(run(self.b, "show", "HEAD:local"), "draft")
        self.assertEqual(run(self.b, "show", ":later"), "later")
        self.assertFalse((self.b / "remote").exists())

    def test_snapshot_replaced_file_with_directory(self):
        self.pair()
        folder = self.b / "a.txt"
        folder.unlink()
        folder.mkdir()
        (folder / ".env").write_text("excluded")
        (folder / "note").write_text("keep")
        self.assertIn("快照", pull(inspect(self.b), []))
        self.assertEqual(run(self.b, "ls-files"), "a.txt/note")
        self.assertEqual((folder / ".env").read_text(), "excluded")

    def test_unrelated_histories(self):
        self.pair()
        run(self.b, "checkout", "--orphan", "other")
        run(self.b, "commit", "-m", "unrelated")
        run(self.b, "branch", "--set-upstream-to=origin/main")
        before = inspect(self.b)
        with self.assertRaisesRegex(Stop, "共同历史"):
            pull(before, [])
        self.assertEqual(before, inspect(self.b))

    def test_failed_snapshot_stops_before_fetch(self):
        self.pair()
        before = inspect(self.b)
        (self.b / "a.txt").write_text("draft")
        run(self.b, "config", "user.name", "")
        with patch("relay.fetch") as fetch, self.assertRaisesRegex(Stop, "commit"):
            pull(before, [])
        fetch.assert_not_called()
        self.assertEqual(inspect(self.b), before)
        self.assertEqual((self.b / "a.txt").read_text(), "draft")

    def test_ignored_collision(self):
        self.pair()
        (self.b / ".git/info/exclude").write_text("cache\n")
        (self.b / "cache").write_text("local")
        (self.b / "draft").write_text("local")
        (self.a / "cache").write_text("server")
        self.send(self.a)
        with self.assertRaisesRegex(Stop, "本地快照.*cache"):
            pull(inspect(self.b), [])
        self.assertEqual(run(self.b, "show", "HEAD:draft"), "local")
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
        self.assertIn("快照", pull(inspect(self.b), []))
        plan = preview(inspect(self.b), [])
        self.assertFalse(plan.changes)
        self.assertEqual(plan.ahead, 1)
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

    def test_preview_snapshot_and_save_snapshot(self):
        self.pair()
        (self.b / "local.txt").write_text("draft")
        (self.b / ".env").write_text("secret")
        before = inspect(self.b).head
        with patch("relay.fetch") as fetch:
            plan = preview_snapshot(inspect(self.b), [])
            self.assertEqual(dict(plan.changes), {"local.txt": "新增"})
            self.assertIn((".env", "可能含密码或密钥"), plan.skipped)
            (self.b / "local.txt").write_text("edited")
            with self.assertRaisesRegex(Stop, "预览后"):
                save_snapshot(plan, [], "", "本地快照")
            plan = preview_snapshot(inspect(self.b), [])
            result = save_snapshot(plan, [], "", "保存进度")
            fetch.assert_not_called()
        self.assertIn("已保存快照", result)
        head = inspect(self.b).head
        self.assertNotEqual(head, before)
        self.assertEqual(run(self.b, "show", "HEAD:local.txt"), "edited")
        self.assertEqual(run(self.base / "origin.git", "rev-parse", "HEAD"), before)

    def test_sync_without_snapshot(self):
        self.pair()
        (self.b / "draft.txt").write_text("untracked")
        plan = preview(inspect(self.b), [], sync=True, take_snapshot=False)
        self.assertEqual((plan.changes, plan.ahead, plan.behind, plan.dirty), ((), 0, 0, True))
        self.assertEqual(publish(plan, [], "", "sync", sync=True, take_snapshot=False), "已是最新")
        (self.a / "remote.txt").write_text("from remote")
        self.send(self.a)
        plan = preview(inspect(self.b), [], sync=True, take_snapshot=False)
        self.assertEqual((plan.ahead, plan.behind, plan.dirty), (0, 1, True))
        result = publish(plan, [], "", "sync", sync=True, take_snapshot=False)
        self.assertIn("快进", result)
        self.assertIn("保留未提交改动", result)
        self.assertEqual((self.b / "draft.txt").read_text(), "untracked")
        self.assertEqual((self.b / "remote.txt").read_text(), "from remote")
        (self.b / "a.txt").write_text("dirty tracked")
        (self.a / "remote2.txt").write_text("second")
        self.send(self.a)
        with self.assertRaisesRegex(Stop, "保存当前快照"):
            preview(inspect(self.b), [], sync=True, take_snapshot=False)
        run(self.b, "checkout", "--", "a.txt")
        run(self.b, "add", "draft.txt")
        run(self.b, "commit", "-m", "saved")
        plan = preview(inspect(self.b), [], sync=True, take_snapshot=False)
        (self.b / "extra.txt").write_text("staged after")
        run(self.b, "add", "extra.txt")
        with self.assertRaisesRegex(Stop, "暂存区变化"):
            publish(plan, [], "", "sync", sync=True, take_snapshot=False)

    def test_open_in_vscode_and_safe_abort_merge(self):
        from relay import MergeConflict, open_in_vscode, safe_abort_merge

        self.pair()
        # open_in_vscode：含空格中文目录，无 shell=True；缺失时抛中文 Stop
        spaced = self.base / "中文 目录"
        spaced.mkdir()
        with patch("relay._find_vscode_command", return_value=["/usr/local/bin/code"]), \
                patch("relay.subprocess.Popen") as popen:
            open_in_vscode(spaced)
            popen.assert_called_once()
            args, kwargs = popen.call_args
            self.assertEqual(args[0], ["/usr/local/bin/code", str(spaced)])
            self.assertNotIn("shell", kwargs)

        with patch("relay._find_vscode_command", return_value=None):
            with self.assertRaisesRegex(Stop, "未检测到 VS Code"):
                open_in_vscode(spaced)

        # 无 MERGE_HEAD 时拒绝放弃合并
        with self.assertRaisesRegex(Stop, "不在合并冲突状态"):
            safe_abort_merge(self.b)

        # 构造分叉冲突 + 未跟踪文件 + 已忽略文件 + 非冲突跟踪文件 + 新暂存文件 + 冲突手工编辑
        (self.b / ".gitignore").write_text("ignored.log\n", encoding="utf-8")
        (self.b / "keep.txt").write_text("base-keep\n", encoding="utf-8")
        run(self.b, "add", ".gitignore", "keep.txt")
        run(self.b, "commit", "-m", "add base files")
        self.send(self.b)
        run(self.a, "pull", "--ff-only")

        (self.a / "a.txt").write_text("remote-change\n", encoding="utf-8")
        self.send(self.a)

        (self.b / "a.txt").write_text("local-change\n", encoding="utf-8")
        (self.b / "untracked.txt").write_text("keep-untracked\n", encoding="utf-8")
        (self.b / "ignored.log").write_text("keep-ignored\n", encoding="utf-8")
        with self.assertRaises(MergeConflict):
            pull(inspect(self.b), [])
        snap_head = run(self.b, "rev-parse", "HEAD")

        # 冲突后手工修改冲突文件、修改非冲突跟踪文件、并新暂存一个文件
        (self.b / "a.txt").write_text("manual-conflict-edit\n", encoding="utf-8")
        (self.b / "keep.txt").write_text("keep-dirty-uncommitted\n", encoding="utf-8")
        (self.b / "new_staged.txt").write_text("staged-during-conflict\n", encoding="utf-8")
        run(self.b, "add", "new_staged.txt")

        res = safe_abort_merge(self.b)
        self.assertEqual(res.head, snap_head)
        self.assertFalse((self.b / ".git/MERGE_HEAD").exists())
        # 本地快照、未跟踪、已忽略、非冲突修改及新暂存文件全部保留
        self.assertEqual((self.b / "untracked.txt").read_text(encoding="utf-8"), "keep-untracked\n")
        self.assertEqual((self.b / "ignored.log").read_text(encoding="utf-8"), "keep-ignored\n")
        self.assertEqual((self.b / "keep.txt").read_text(encoding="utf-8"), "keep-dirty-uncommitted\n")
        self.assertEqual((self.b / "new_staged.txt").read_text(encoding="utf-8"), "staged-during-conflict\n")
        # keep.txt 本身已被 git merge --abort 保留，new_staged.txt 由安全备份自动恢复
        self.assertIn("new_staged.txt", res.restored)
        self.assertIn("keep.txt", res.backed_up)
        # 冲突文件回到本地快照内容，手工编辑已安全备份在 .git/reporelay-merge-backup-*
        self.assertEqual((self.b / "a.txt").read_text(encoding="utf-8"), "local-change\n")
        self.assertIsNotNone(res.backup_dir)
        self.assertEqual((res.backup_dir / "a.txt").read_text(encoding="utf-8"), "manual-conflict-edit\n")

    def test_merge_pending_and_finish_merge(self):
        from relay import MergeConflict, MergePending, finish_merge

        self.pair()
        with self.assertRaisesRegex(Stop, "不在合并状态"):
            finish_merge(self.b)

        (self.a / "a.txt").write_text("remote-v\n", encoding="utf-8")
        self.send(self.a)
        (self.b / "a.txt").write_text("local-v\n", encoding="utf-8")
        with self.assertRaises(MergeConflict):
            pull(inspect(self.b), [])

        # 仍有冲突时拒绝 finish_merge
        with self.assertRaises(MergeConflict):
            finish_merge(self.b)

        # 仍含冲突标记即使 git add 也被拦截
        (self.b / "a.txt").write_text("<<<<<<< HEAD\nlocal\n=======\nremote\n>>>>>>> other\n", encoding="utf-8")
        run(self.b, "add", "a.txt")
        with self.assertRaises(MergePending):
            inspect(self.b)
        with self.assertRaisesRegex(Stop, "残留冲突标记"):
            finish_merge(self.b)

        # 清理标记并暂存后完成合并（模拟 GIT_EDITOR 被污染也应正常完成）
        (self.b / "a.txt").write_text("merged-ok\n", encoding="utf-8")
        run(self.b, "add", "a.txt")
        with patch.dict(os.environ, {"GIT_EDITOR": "false"}):
            head = finish_merge(self.b)
        self.assertFalse((self.b / ".git/MERGE_HEAD").exists())
        self.assertEqual(run(self.b, "rev-parse", "HEAD"), head)
        self.assertEqual((self.b / "a.txt").read_text(encoding="utf-8"), "merged-ok\n")
        self.assertEqual(inspect(self.b).head, head)

    def test_open_in_file_manager(self):
        import sys
        from relay import open_in_file_manager

        spaced = self.base / "中文 目录"
        spaced.mkdir()
        with patch("relay.subprocess.Popen") as popen:
            open_in_file_manager(spaced)
            popen.assert_called_once()
            args, kwargs = popen.call_args
            expected_cmd = "explorer.exe" if os.name == "nt" else "open"
            if os.name == "nt" or sys.platform == "darwin":
                self.assertEqual(args[0], [expected_cmd, os.path.abspath(spaced)])
            self.assertNotIn("shell", kwargs)

        with self.assertRaisesRegex(Stop, "无效"):
            open_in_file_manager("")
        with self.assertRaisesRegex(Stop, "不可用"):
            open_in_file_manager(self.base / "not-exist")
