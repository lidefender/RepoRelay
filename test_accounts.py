import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from PySide6.QtCore import QSettings

from accounts import Accounts, DEFAULT
import github_projects as github
import manifest
from relay import Stop, batch, inspect, preview, publish, pull, reason, run


class Credentials(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.settings = QSettings(str(self.root / "config.ini"), QSettings.IniFormat)
        self.paths = {name: self.root / ("private " + name) for name in ["alice", "bob"]}
        for p in self.paths.values():
            p.write_text("TEST-KEY-CONTENT")
        self.store = Accounts(self.settings)
        self.store.replace([(n, str(p)) for n, p in self.paths.items()])

    def test_binding_and_deletion(self):
        repo = self.root / "local"
        a = "https://github.com/Alice/project.git"
        b = "git@github.com:Bob/project.git"
        self.assertEqual(self.store.identity(repo, a).login, "alice")
        self.store.bind(repo, a, "bob")
        store = Accounts(self.settings)
        self.assertEqual(store.identity(repo, "git@github.com:alice/project.git").login, "bob")
        self.assertEqual(store.selected(repo, b), "")
        self.assertEqual(store.identity(repo, b).login, "bob")
        self.assertIn("密钥", reason(self.root, self.paths["alice"].name, False, store.identity(repo, b)))
        self.assertNotIn("TEST-KEY-CONTENT", self.settings.value("accounts_v1"))
        store.replace([("alice", str(self.paths["alice"]))])
        for url in [a, b, "https://github.com/team/project"]:
            with self.assertRaises(Stop):
                store.identity(repo, url).check()
        store.bind(repo, a, "")
        self.paths["alice"].unlink()
        with self.assertRaises(Stop):
            store.identity(repo, a).check()
        store.bind(repo, a, DEFAULT)
        store.identity(repo, a).check()

    def test_legacy_and_validation(self):
        self.settings.remove("accounts_v1")
        self.settings.setValue("key", str(self.paths["alice"]))
        store = Accounts(self.settings)
        identity = store.identity(self.root, "git@github.com:team/project.git")
        self.assertEqual(identity.filename, str(self.paths["alice"]))
        self.assertFalse(identity.login)
        for name in ["-option", "", "user/name", "a b"]:
            with self.assertRaises(Stop):
                store.replace([(name, str(self.paths["bob"]))])
        with self.assertRaises(Stop):
            store.replace([("a", str(self.paths["bob"])), ("A", str(self.paths["alice"]))])
        self.assertEqual(store.keys, {})

    def test_scoped_cli(self):
        sentinel = b"SYNTHETIC-TEST-ONLY"
        def invoke(args, **kw):
            self.assertNotIn(sentinel.decode(), str(args))
            env = kw["env"]
            self.assertNotIn("GITHUB_TOKEN", env)
            if args[1] == "auth":
                self.assertEqual(args[-2:], ["--user", "bob"])
                self.assertNotIn("GH_TOKEN", env)
                return subprocess.CompletedProcess(args, 0, sentinel)
            self.assertEqual(env["GH_TOKEN"], sentinel.decode())
            self.assertNotIn("switch", args)
            return subprocess.CompletedProcess(args, 1, b"", sentinel)
        with patch.dict(os.environ, GH_TOKEN="inherited", GITHUB_TOKEN="inherited"), patch(
                "github_projects.subprocess.run", side_effect=invoke):
            with self.assertRaises(Stop) as exc:
                github.gh("repo", "list", "bob", login="bob")
            self.assertNotIn(sentinel.decode(), str(exc.exception))
            self.assertEqual(os.environ["GH_TOKEN"], "inherited")
        with patch("github_projects.gh") as gh:
            with self.assertRaises(Stop):
                github.create_private("alice/project", "bob")
            gh.assert_not_called()
            gh.side_effect = ["bob", "", json.dumps(dict(nameWithOwner="bob/project",
                isPrivate=True, sshUrl="git@github.com:bob/project.git"))]
            github.create_private("bob/project", "bob")
            self.assertTrue(all(c.kwargs["login"] == "bob" for c in gh.call_args_list))

    @unittest.skipIf(os.name == "nt", "临时 POSIX SSH 替身")
    def test_two_accounts_git_roundtrip(self):
        # 真实 Git 走本地测试传输；任何选错的私钥、身份配置或协议都会失败。
        shim = self.root / "ssh"
        shim.write_text("""#!/bin/sh
set -eu
case "$*" in
  *"-F none"*"IdentitiesOnly=yes"*) ;;
  *) exit 11;;
esac
while [ "$1" != "-i" ]; do shift; done
key=$2
shift 2
for command do :; done
case "$command" in
  *alice/project.git*) owner=alice;;
  *bob/project.git*) owner=bob;;
  *) exit 12;;
esac
[ "$key" = "$FIXTURE/private $owner" ] || exit 13
case "$command" in
  git-upload-pack*) exec git-upload-pack "$FIXTURE/$owner.git";;
  git-receive-pack*) exec git-receive-pack "$FIXTURE/$owner.git";;
  *) exit 14;;
esac
""")
        shim.chmod(0o755)
        config = self.root / "git-config"
        config.write_text("[user]\n name = test\n email = local@example.invalid\n")
        env = patch.dict(os.environ, FIXTURE=str(self.root), PATH=str(self.root)+os.pathsep+os.environ["PATH"],
                         GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM="1",
                         GIT_ALLOW_PROTOCOL="ssh", GIT_SSH_VARIANT="ssh")
        env.start()
        self.addCleanup(env.stop)
        roots = [self.root / "Win", self.root / "Mac"]
        for folder in roots:
            folder.mkdir()
        urls = {"alice": "https://github.com/alice/project.git", "bob": "git@github.com:bob/project.git"}
        for name, url in urls.items():
            run(self.root, "init", "--bare", "-b", "main", name+".git")
            run(roots[0], "init", "-b", "main", name)
            path = roots[0] / name
            run(path, "remote", "add", "origin", url)
            (path / "work").write_text(name)
        def sync(folder, sending):
            paths = [folder / n for n in urls]
            keys = {p: self.store.identity(p, inspect(p).url) for p in paths}
            def action(p):
                if sending:
                    return publish(preview(inspect(p), [], keys[p]), [], keys[p], "snapshot")
                return pull(inspect(p), [], keys[p])
            results = {}
            batch(paths, action, results.__setitem__)
            for p in paths:
                self.assertIsInstance(results[p], str, str(results[p]))
        sync(roots[0], True)
        serialized = manifest.export(roots[0], [inspect(roots[0] / n) for n in urls])
        self.assertNotIn("private ", serialized)
        entries = json.loads(serialized)
        keys = {e["path"]: self.store.identity(roots[1] / e["path"], e["url"]) for e in entries}
        results = {}
        manifest.restore(roots[1], entries, keys, results.__setitem__)
        self.assertEqual(list(results.values()), ["克隆完成", "克隆完成"])
        for name in urls:
            (roots[1] / name / "work").write_text("updated " + name)
        sync(roots[1], True)
        sync(roots[0], False)
        for name, url in urls.items():
            self.assertEqual((roots[0] / name / "work").read_text(), "updated " + name)
            self.assertEqual(inspect(roots[0] / name).url, url)
            self.assertEqual(run(roots[0] / name, "log", "-1", "--format=%ae"), "local@example.invalid")

    def test_gh_only_and_dual_auth_accounts(self):
        repo = self.root / "local"
        gh_url = "git@github.com:charlie/demo.git"
        other_url = "git@gitlab.com:charlie/demo.git"

        # 仅 gh 授权：无 SSH 私钥也能通过 check() 并自动匹配
        self.store.add_verified_gh("Charlie")
        self.assertIn("charlie", self.store.gh)
        self.assertNotIn("charlie", self.store.keys)
        self.assertIn("charlie", self.store.logins)
        ident = self.store.identity(repo, gh_url)
        self.assertEqual(ident.login, "charlie")
        self.assertEqual(ident.effective_transport, "gh")
        self.assertTrue(ident.gh)
        self.assertEqual(ident.filename, "")
        ident.check()

        # 非 GitHub 远端使用 gh 凭证时提前拦截
        self.store.bind(repo, other_url, "charlie")
        with self.assertRaisesRegex(Stop, "github.com"):
            self.store.identity(repo, other_url).check()

        # 双授权共存：默认优先 SSH，可按账号切换为优先 gh
        self.store.add_verified_gh("alice")
        alice_url = "https://github.com/alice/demo.git"
        reloaded = Accounts(self.settings)
        self.assertEqual(reloaded.identity(repo, alice_url).effective_transport, "ssh")
        reloaded.replace([
            ("alice", str(self.paths["alice"]), True, "gh"),
            ("charlie", "", True, "ssh"),
        ])
        self.assertEqual(reloaded.identity(repo, alice_url).effective_transport, "gh")
        self.assertIn("bob", reloaded.removed)

        # 既无私钥又未启用 gh 的行拒绝保存
        with self.assertRaisesRegex(Stop, "至少配置"):
            reloaded.replace([("dave", "", False, "ssh")])

        # 仅保留 gh 账号时，未配置账号的仓库不静默降级
        reloaded.replace([("charlie", "", True, "gh")])
        with self.assertRaises(Stop):
            reloaded.identity(repo, "git@github.com:stranger/demo.git").check()

    def test_gh_transport_git_command_isolation_and_token_scrub(self):
        self.store.add_verified_gh("charlie")
        ident = self.store.identity(self.root, "git@github.com:charlie/demo.git")
        sentinel = "gho_SECRET_TEST_TOKEN_999"

        captured = {}

        def fake_run(cmd, **kw):
            captured["cmd"] = cmd
            captured["env"] = kw["env"]
            return subprocess.CompletedProcess(cmd, 128, b"", f"fatal: auth failed for {sentinel}".encode())

        with patch.dict(os.environ, GITHUB_TOKEN="leaked_env", GH_DEBUG="api"), \
             patch("github_projects.token_for", return_value=sentinel), \
             patch("github_projects.gh_executable", return_value="/opt/homebrew/bin/gh"), \
             patch("relay.subprocess.run", side_effect=fake_run):
            with self.assertRaises(Stop) as ctx:
                run(self.root, "fetch", "origin", key=ident)

        # Token 绝不出现在命令行或错误日志中
        self.assertNotIn(sentinel, " ".join(captured["cmd"]))
        self.assertNotIn(sentinel, str(ctx.exception))
        self.assertIn("***", str(ctx.exception))
        self.assertEqual(captured["env"]["GH_TOKEN"], sentinel)
        self.assertNotIn("GITHUB_TOKEN", captured["env"])
        self.assertNotIn("GH_DEBUG", captured["env"])
        # 先清空全局与 URL 级 helper，再注入隔离的 gh git-credential
        cmd_str = " ".join(captured["cmd"])
        self.assertIn("-c credential.helper=", cmd_str)
        self.assertIn("-c credential.https://github.com.helper= -c credential.https://github.com.helper=!/opt/homebrew/bin/gh auth git-credential", cmd_str)
        self.assertIn("url.https://github.com/.insteadOf=git@github.com:", cmd_str)
        self.assertIn("url.https://github.com/.insteadOf=ssh://git@ssh.github.com:443/", cmd_str)
