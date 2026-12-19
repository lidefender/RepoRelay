"""dsh_pack.py 单元测试（全隔离临时目录，绝不读写真实 ~/.dsh）。"""
import json
import os
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path

import dsh_pack
from relay import Stop


def make_fixture_dsh(dsh_home: Path, plugin_src: Path):
    profile = dsh_home / "profiles" / "desktop"
    profile.mkdir(parents=True, exist_ok=True)
    (dsh_home / ".credentials.yaml").write_text("openai: sk-test-secret-123\n", encoding="utf-8")
    (dsh_home / "cordis.patch.yml").write_text(
        "# user patch\n- id: custom\n  customSkillDirs:\n"
        f"    - '{dsh_home.as_posix()}/skill-groups/core'\n",
        encoding="utf-8",
    )
    (profile / "cordis.patch.yml").write_text(
        "# 顶部注释\n"
        "- id: my-plugin\n"
        "  enabled: true\n\n"
        "- id: llm-pi-ai\n"
        "  providers:\n"
        "    - name: demo\n"
        "      apiKey: sk-inline-fake-key-999\n\n"
        "- id: agent-default-model\n"
        "  model: demo\n\n"
        "- id: subagent-model-selection-settings\n"
        "  mode: auto\n",
        encoding="utf-8",
    )
    link_rel = os.path.relpath(plugin_src, profile)
    pkg = {
        "name": "desktop-profile",
        "dependencies": {
            "@local/demo-plugin": f"link:{link_rel}",
            "some-registry-pkg": "^1.2.3",
        },
    }
    (profile / "package.json").write_text(json.dumps(pkg, indent=2) + "\n", encoding="utf-8")
    (profile / "pnpm-workspace.yaml").write_text("packages: []\n", encoding="utf-8")

    # 技能目录：含正常文档 token_guide.md、源码 token_count.py，以及真正的密钥 .env
    sg = dsh_home / "skill-groups" / "core"
    sg.mkdir(parents=True)
    (sg / "SKILL.md").write_text("# skill\n", encoding="utf-8")
    (sg / "token_count.py").write_text("def count(x): return len(x)\n", encoding="utf-8")
    (sg / "secret_guide.md").write_text("how to manage secrets\n", encoding="utf-8")
    (sg / "api_token.json").write_text('{"token": "tok-abc"}\n', encoding="utf-8")

    # 本地插件源码：含正常 tokenizer.py、node_modules（应排除）和 .env（应分流至密钥包）
    plugin_src.mkdir(parents=True, exist_ok=True)
    (plugin_src / "package.json").write_text(json.dumps({"name": "@local/demo-plugin", "version": "1.0.0"}) + "\n", encoding="utf-8")
    (plugin_src / "index.js").write_text("export default {}\n", encoding="utf-8")
    (plugin_src / "tokenizer.py").write_text("# safe code\n", encoding="utf-8")
    (plugin_src / ".env").write_text("PLUGIN_KEY=super-secret\n", encoding="utf-8")
    (plugin_src / "node_modules").mkdir()
    (plugin_src / "node_modules" / "skip.js").write_text("ignored\n", encoding="utf-8")


class DshPackTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()
        self.src_dsh = self.base / "src" / ".dsh"
        self.dst_dsh = self.base / "dst" / ".dsh"
        self.plugin_src = self.base / "demo-plugin"
        self.sync_dir = self.base / "dsh-config"
        make_fixture_dsh(self.src_dsh, self.plugin_src)

    def tearDown(self):
        self._tmp.cleanup()

    def test_secret_filename_classifier_avoids_code_and_docs(self):
        for yes in (
            ".credentials.yaml", ".credentials.yml", ".credentials-prod.yaml",
            ".env", ".env.local", "prod.env", "cert.pem", "priv.key",
            "id_rsa", "id_ed25519", ".npmrc", "api_token.json", "my_secret.yaml",
        ):
            self.assertTrue(dsh_pack.is_secret_filename(yes), yes)
        for no in (
            "token_count.py", "tokenizer.py", "auth_token.mjs", "secret_guide.md",
            "package.json", "cordis.patch.yml", "SKILL.md",
            "id_ed25519.pub", ".credentials.yaml.bak", "config.env.example",
        ):
            self.assertFalse(dsh_pack.is_secret_filename(no), no)

    def test_export_splits_secrets_updates_gitignore_and_warns_without_leak(self):
        (self.sync_dir / ".git").mkdir(parents=True)
        (self.sync_dir / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

        res = dsh_pack.export_dsh_config(self.src_dsh, self.sync_dir)
        self.assertIsNotNone(res.secrets_zip)
        self.assertTrue(res.secrets_zip.is_file())
        self.assertEqual(res.secret_count, 3)  # .credentials.yaml, api_token.json, plugins/.env
        self.assertTrue(res.gitignore_updated)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(res.secrets_zip.stat().st_mode), 0o600)

        # 展开目录不含密钥文件，但保留正常源码与文档
        self.assertFalse((self.sync_dir / "dsh" / ".credentials.yaml").exists())
        self.assertFalse((self.sync_dir / "dsh" / "skill-groups" / "core" / "api_token.json").exists())
        self.assertFalse((self.sync_dir / "plugins" / "demo-plugin" / ".env").exists())
        self.assertTrue((self.sync_dir / "dsh" / "skill-groups" / "core" / "token_count.py").is_file())
        self.assertTrue((self.sync_dir / "dsh" / "skill-groups" / "core" / "secret_guide.md").is_file())
        self.assertTrue((self.sync_dir / "plugins" / "demo-plugin" / "tokenizer.py").is_file())
        self.assertFalse((self.sync_dir / "plugins" / "demo-plugin" / "node_modules").exists())

        # 密钥 zip 内容核对
        with zipfile.ZipFile(res.secrets_zip, "r") as zf:
            names = set(zf.namelist())
        self.assertEqual(names, {
            "dsh/.credentials.yaml",
            "dsh/skill-groups/core/api_token.json",
            "plugins/demo-plugin/.env",
        })

        # .gitignore 包含密钥保护规则，且二次导出保留 .git / .gitignore / 旧密钥 zip
        gi = (self.sync_dir / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("dsh-secrets*.zip", gi)
        self.assertIn(".credentials.yaml", gi)
        self.assertIn("id_ed25519", gi)

        # 明文 apiKey 告警但不泄露 key 值
        warn_text = "\n".join(res.warnings)
        self.assertIn("疑似明文 apiKey", warn_text)
        self.assertNotIn("sk-inline-fake-key-999", warn_text)

        first_zip = res.secrets_zip
        res2 = dsh_pack.export_dsh_config(self.src_dsh, self.sync_dir, include_models=False)
        self.assertFalse(res2.gitignore_updated)
        self.assertTrue((self.sync_dir / ".git" / "HEAD").is_file())
        self.assertTrue(first_zip.is_file())
        patched = (self.sync_dir / "dsh" / "profiles" / "desktop" / "cordis.patch.yml").read_text(encoding="utf-8")
        self.assertIn("# 顶部注释", patched)
        self.assertIn("- id: my-plugin", patched)
        self.assertNotIn("llm-pi-ai", patched)
        self.assertNotIn("agent-default-model", patched)

    def test_import_preserves_existing_secrets_and_models_and_plugin_only_upgrade(self):
        exp = dsh_pack.export_dsh_config(self.src_dsh, self.sync_dir)

        # 目标机已存在旧密钥和旧模型配置
        dst_profile = self.dst_dsh / "profiles" / "desktop"
        dst_profile.mkdir(parents=True)
        (self.dst_dsh / ".credentials.yaml").write_text("openai: EXISTING-LOCAL-KEY\n", encoding="utf-8")
        (dst_profile / "cordis.patch.yml").write_text(
            "- id: llm-pi-ai\n"
            "  providers:\n"
            "    - name: local-only-model\n",
            encoding="utf-8",
        )

        # 导入：默认不覆盖已有密钥，且 restore_models=False 保留目标机模型
        imp = dsh_pack.import_dsh_config(
            self.sync_dir, self.dst_dsh,
            secrets_zip=exp.secrets_zip,
            restore_models=False,
            overwrite_secrets=False,
        )
        self.assertEqual((self.dst_dsh / ".credentials.yaml").read_text(encoding="utf-8"),
                         "openai: EXISTING-LOCAL-KEY\n")
        self.assertIn("dsh/.credentials.yaml", imp.kept_secrets)
        self.assertIn("dsh/skill-groups/core/api_token.json", imp.restored_secrets)
        self.assertIn("plugins/demo-plugin/.env", imp.restored_secrets)
        self.assertTrue((self.dst_dsh / dsh_pack.PLUGINS_RESTORE_DIR / "demo-plugin" / ".env").is_file())
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE((self.dst_dsh / dsh_pack.PLUGINS_RESTORE_DIR / "demo-plugin" / ".env").stat().st_mode), 0o600)

        # 路径改写与目标机现有模型保留
        dst_user_patch = (self.dst_dsh / "cordis.patch.yml").read_text(encoding="utf-8")
        self.assertIn(self.dst_dsh.as_posix() + "/skill-groups/core", dst_user_patch)
        dst_desk_patch = (dst_profile / "cordis.patch.yml").read_text(encoding="utf-8")
        self.assertIn("local-only-model", dst_desk_patch)
        self.assertIn("- id: my-plugin", dst_desk_patch)
        self.assertNotIn("sk-inline-fake-key-999", dst_desk_patch)

        # package.json link: 改写为 POSIX 绝对路径 + pending-install 兼容格式
        dst_pkg = json.loads((dst_profile / "package.json").read_text(encoding="utf-8"))
        self.assertTrue(dst_pkg["dependencies"]["@local/demo-plugin"].startswith("link:" + self.dst_dsh.as_posix()))
        pending = json.loads((self.dst_dsh / dsh_pack.PENDING_INSTALL_FILE).read_text(encoding="utf-8"))
        self.assertEqual(pending["version"], 1)
        self.assertEqual(pending["plugins"][0]["packageName"], "@local/demo-plugin")
        self.assertTrue(imp.backup_dir is not None and imp.backup_dir.is_dir())

        # 强制覆盖密钥时先备份再覆盖
        imp2 = dsh_pack.import_dsh_config(
            self.sync_dir, self.dst_dsh,
            secrets_zip=exp.secrets_zip,
            restore_configs=False,
            restore_skills=False,
            restore_plugins=False,
            overwrite_secrets=True,
        )
        self.assertIn("dsh/.credentials.yaml", imp2.restored_secrets)
        self.assertEqual((self.dst_dsh / ".credentials.yaml").read_text(encoding="utf-8"),
                         "openai: sk-test-secret-123\n")
        self.assertEqual(
            (imp2.backup_dir / "dsh" / ".credentials.yaml").read_text(encoding="utf-8"),
            "openai: EXISTING-LOCAL-KEY\n",
        )

        # 仅升级插件场景：不动密钥和配置
        (self.dst_dsh / ".credentials.yaml").write_text("KEEP-ME\n", encoding="utf-8")
        (dst_profile / "cordis.patch.yml").write_text("KEEP-PATCH\n", encoding="utf-8")
        imp3 = dsh_pack.import_dsh_config(
            self.sync_dir, self.dst_dsh,
            restore_configs=False, restore_skills=False, restore_plugins=True, restore_secrets=False,
        )
        self.assertEqual(imp3.plugins_queued, ("demo-plugin",))
        self.assertEqual((self.dst_dsh / ".credentials.yaml").read_text(encoding="utf-8"), "KEEP-ME\n")
        self.assertEqual((dst_profile / "cordis.patch.yml").read_text(encoding="utf-8"), "KEEP-PATCH\n")

    def test_security_guards_sha_zip_slip_symlink_and_foreign_dir(self):
        # 拒绝清理非 RepoRelay 导出的目录
        foreign = self.base / "foreign"
        foreign.mkdir()
        (foreign / "manifest.json").write_text('{"packer":"other"}\n', encoding="utf-8")
        with self.assertRaises(Stop):
            dsh_pack.export_dsh_config(self.src_dsh, foreign)

        # 篡改 manifest 文件 sha256 整体拒绝
        exp = dsh_pack.export_dsh_config(self.src_dsh, self.sync_dir)
        (self.sync_dir / "dsh" / "cordis.patch.yml").write_text("tampered\n", encoding="utf-8")
        with self.assertRaises(Stop):
            dsh_pack.import_dsh_config(self.sync_dir, self.dst_dsh)
        self.assertFalse((self.dst_dsh / "cordis.patch.yml").exists())

        # 重新导出干净目录，构造含 zip-slip / 符号链接 / 未授权路径的密钥包
        dsh_pack.export_dsh_config(self.src_dsh, self.sync_dir)
        evil_zip = self.base / "evil.zip"
        with zipfile.ZipFile(evil_zip, "w") as zf:
            zf.writestr("../escape.txt", "bad")
        with self.assertRaises(Stop):
            dsh_pack.import_dsh_config(self.sync_dir, self.dst_dsh, secrets_zip=evil_zip)

        unauth_zip = self.base / "unauth.zip"
        with zipfile.ZipFile(unauth_zip, "w") as zf:
            zf.writestr("dsh/profiles/desktop/package.json", "{}")
        with self.assertRaises(Stop):
            dsh_pack.import_dsh_config(self.sync_dir, self.dst_dsh, secrets_zip=unauth_zip)

        sym_zip = self.base / "sym.zip"
        with zipfile.ZipFile(sym_zip, "w") as zf:
            info = zipfile.ZipInfo("dsh/.credentials.yaml")
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, "/etc/passwd")
        with self.assertRaises(Stop):
            dsh_pack.import_dsh_config(self.sync_dir, self.dst_dsh, secrets_zip=sym_zip)
        _ = exp


if __name__ == "__main__":
    unittest.main()
