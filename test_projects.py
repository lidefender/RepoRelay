import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import github_projects as github
import manifest
import projects
from relay import Stop, inspect, run


class ProjectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "code"
        self.path = self.root / "tools" / "项目 [a]"
        self.path.mkdir(parents=True)
        self.remote = self.base / "remote"
        self.url = "git@github.com:example/project.git"
        config = self.base / "config"
        config.write_text("[user]\n name = local\n email = test@example.invalid\n")
        self.use(patch.dict(os.environ, GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM="1"))
        run(self.base, "init", "--bare", "-b", "main", str(self.remote))
        run(self.root, "init", "-b", "main")
        (self.root / ".gitignore").write_bytes(b"*.cache\r\n")
        (self.path / "source").write_text("initial")
        (self.path / "data.cache").write_text("ignore")
        run(self.root, "add", ".")
        run(self.root, "commit", "-m", "parent")
        # 只为网络命令临时重写地址，Git 仍实际对本地裸仓执行推送、抓取与校验。
        def local(p, *args, **kwargs):
            if args[0] in ("ls-remote", "fetch", "push") and "--get-url" not in args:
                args = ("-c", f"url.{self.remote.as_posix()}.insteadOf={self.url}", *args)
            return run(p, *args, **kwargs)
        self.use(patch("projects.run", side_effect=local))
        self.use(patch("relay.run", side_effect=local))

    def use(self, mock):
        self.addCleanup(mock.stop)
        return mock.start()

    def test_existing_and_handover(self):
        (self.root / "unrelated").write_text("keep")
        run(self.root, "add", "unrelated")
        (self.path / "source").write_text("snapshot")
        (self.path / ".env").write_text("ignored")
        (self.path / ".credentials.yaml").write_text("test")
        plan = projects.prepare(self.root, self.path, self.url, False)
        self.assertEqual(plan.plan.changes, (("source", "新增"),))
        self.assertIn(".credentials.yaml", dict(plan.plan.skipped))
        self.assertEqual(plan.parent.tracked, ("source",))
        self.assertFalse(run(self.path, "remote"))
        tip = projects.send(plan, "", "first")
        self.assertEqual(run(self.remote, "show", "main:source"), "snapshot")
        self.assertTrue(run(self.root, "ls-files", "tools"))
        projects.handover(plan, tip)
        self.assertFalse(run(self.root, "ls-files", "tools"))
        self.assertEqual(run(self.root, "diff", "--cached", "--name-only"), "unrelated")
        self.assertEqual((self.path / "source").read_text(), "snapshot")
        self.assertIn(b"\r\n/tools/", (self.root / ".gitignore").read_bytes())
        self.assertTrue(run(self.root, "check-ignore", "--no-index", "--stdin", "-z",
                            data="tools/项目 [a]/\0".encode()))
        retry = projects.prepare(self.root, self.path, self.url, False)
        self.assertFalse(retry.plan.changes)
        self.assertTrue(retry.parent.ignored)
        self.assertEqual(projects.send(retry, "", "retry"), tip)

    def test_private_create_and_preview_change(self):
        name = "example/project"
        data = dict(sshUrl=self.url, isPrivate=True, nameWithOwner=name)
        gh = self.use(patch("github_projects.gh", side_effect=["example", "", json.dumps(data)]))
        plan = projects.prepare(self.root, self.path, name, True)
        gh.assert_not_called()
        (self.path / "new").write_text("later")
        with self.assertRaisesRegex(Stop, "变化"):
            projects.send(plan, "", "stop")
        gh.assert_not_called()
        plan = projects.prepare(self.root, self.path, name, True)
        tip = projects.send(plan, "", "first")
        self.assertEqual(gh.call_args_list[1].args, ("repo", "create", name, "--private"))
        self.assertEqual(tip.head, run(self.remote, "rev-parse", "main"))
        with self.assertRaisesRegex(Stop, "已有远端"):
            projects.prepare(self.root, self.path, name, True)
        with self.assertRaisesRegex(Stop, "已有远端"):
            projects.prepare(self.root, self.path, "git@example.invalid:other/repo.git", False)
        (self.root / ".gitignore").write_text("later")
        with self.assertRaisesRegex(Stop, "变化"):
            projects.handover(plan, tip)

    def test_guard(self):
        for path in [self.base, self.root, self.root / ".git/objects", self.root / "missing"]:
            with self.assertRaises(Stop):
                projects.prepare(self.root, path, self.url, False)
        run(self.root, "worktree", "add", "--detach", "wt")
        with self.assertRaises(Stop):
            projects.prepare(self.root, self.root / "wt/tools", self.url, False)
        (self.path / "source").write_text("staged")
        run(self.root, "add", "tools")
        with self.assertRaisesRegex(Stop, "已暂存"):
            projects.prepare(self.root, self.path, self.url, False)
        self.assertFalse((self.path / ".git").exists())

    def test_excluded_tracked(self):
        (self.path / "thing.exe").write_text("not transferred")
        run(self.root, "add", "tools")
        run(self.root, "commit", "-m", "binary")
        plan = projects.prepare(self.root, self.path, self.url, False)
        tip = projects.send(plan, "", "first")
        with self.assertRaisesRegex(Stop, "未包含"):
            projects.handover(plan, tip)
        self.assertTrue(run(self.root, "ls-files", "tools"))
        self.assertEqual((self.root / ".gitignore").read_bytes(), b"*.cache\r\n")

    def test_private_verify(self):
        with patch("github_projects.gh", return_value="another") as gh:
            with self.assertRaises(Stop):
                github.create_private("example/project")
            self.assertEqual(gh.call_count, 1)
        with patch("github_projects.gh", side_effect=["example", "", '{"isPrivate":false}']):
            with self.assertRaises(Stop):
                github.create_private("example/project")

    def test_position_map(self):
        data = github.profile()
        self.assertEqual(len(data["children"]), 10)
        rows = [dict(nameWithOwner="lidefender/" + name, isEmpty=False, isArchived=False,
                     defaultBranchRef={"name": "master"}) for name in ("code", "Proxy", "Orca", "------")]
        with patch("github_projects.gh", return_value=json.dumps(rows)):
            choices = github.list_projects()
        self.assertNotIn("code", choices)
        self.assertIn("------", choices)
        selection = {"tools/SyntecGatewayProxy": "Proxy", "github/orca": "Orca"}
        result = github.matched(choices, selection)
        self.assertEqual([item["path"] for item in result], [".", *selection])
        self.assertEqual(result[2]["branch"], "master")
        with self.assertRaises(Stop):
            github.matched(choices, dict(selection, SnapCanvas="Proxy"))
        run(self.root, "remote", "add", "origin", "https://github.com/lidefender/code.git")
        self.assertEqual(json.loads(manifest.export(self.root, [inspect(self.root)])), [data["root"]])
        logs = {}
        manifest.restore(self.root, [data["root"]], "", logs.__setitem__)
        self.assertIn("已有匹配", logs[self.root])

    def test_new_folder_ignore_and_retry(self):
        folder = self.root / "other"
        folder.mkdir()
        (folder / "source").write_text("code")
        plan = projects.prepare(self.root, folder, self.url, False)
        with patch("projects.publish", side_effect=Stop("网络中断")):
            with self.assertRaisesRegex(Stop, "网络中断"):
                projects.send(plan, "", "initial")
        self.assertEqual(run(folder, "remote", "get-url", "origin"), self.url)
        retry = projects.prepare(self.root, folder, self.url, False)
        tip = projects.send(retry, "", "initial")
        projects.handover(retry, tip)
        self.assertIn(b"/other/\r\n", (self.root / ".gitignore").read_bytes())
        self.assertFalse(run(self.root, "status", "--porcelain"))

    def test_no_remote_existing_history_and_ignored_parent(self):
        folder = self.root / "ignored"
        folder.mkdir()
        (self.root / ".gitignore").write_text("/ignored/\n")
        run(folder, "init", "-b", "dev")
        (folder / "work").write_text("version 1")
        run(folder, "add", "work")
        run(folder, "commit", "-m", "first")
        original = run(folder, "rev-parse", "HEAD")
        (folder / "work").write_text("version 2")
        plan = projects.prepare(self.root, folder, self.url, False)
        self.assertEqual(plan.plan.ahead, 1)
        self.assertTrue(plan.parent.ignored)
        tip = projects.send(plan, "", "snapshot")
        self.assertEqual(run(self.remote, "rev-parse", "dev^"), original)
        self.assertEqual(run(self.remote, "show", "dev:work"), "version 2")
        self.assertEqual(projects.handover(plan, tip), "父仓无需修改")

    def test_public_create_and_verify(self):
        name = "example/project"
        bad = dict(sshUrl=self.url, isPrivate=True, nameWithOwner=name)
        with patch("github_projects.gh", side_effect=["example", "", json.dumps(bad)]):
            with self.assertRaisesRegex(Stop, "公开属性"):
                github.create_repo(name, public=True)
        good = dict(sshUrl=self.url, isPrivate=False, nameWithOwner=name)
        gh = self.use(patch("github_projects.gh", side_effect=["example", "", json.dumps(good)]))
        plan = projects.prepare(self.root, self.path, name, True, visibility="public")
        tip = projects.send(plan, "", "public release")
        self.assertEqual(gh.call_args_list[1].args, ("repo", "create", name, "--public"))
        self.assertEqual(tip.head, run(self.remote, "rev-parse", "main"))

    def test_allow_root_no_remote(self):
        solo = self.base / "solo"
        solo.mkdir()
        run(solo, "init", "-b", "main")
        (solo / "app.txt").write_text("root repo")
        with self.assertRaises(Stop):
            projects.prepare(solo, solo, self.url, False)
        plan = projects.prepare(solo, solo, self.url, False, allow_root=True)
        tip = projects.send(plan, "", "solo push")
        self.assertEqual(run(self.remote, "show", "main:app.txt"), "root repo")
        self.assertEqual(tip.url, self.url)

    def test_external_project_prepare_and_guard(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "doc.txt").write_text("external")
        with self.assertRaises(Stop):
            projects.prepare(self.root, outside, self.url, False)
        plan = projects.prepare(self.root, outside, self.url, False, allow_external=True)
        tip = projects.send(plan, "", "external push")
        self.assertEqual(run(self.remote, "show", "main:doc.txt"), "external")
        self.assertEqual(tip.url, self.url)

        nested_root = self.base / "another_repo"
        nested_root.mkdir()
        run(nested_root, "init", "-b", "main")
        nested_child = nested_root / "sub"
        nested_child.mkdir()
        with self.assertRaisesRegex(Stop, "位于另一个 Git 仓库内"):
            projects.prepare(self.root, nested_child, self.url, False, allow_external=True)
