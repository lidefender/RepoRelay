import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

import app
import ssh_setup
from accounts import Accounts
from key_wizard import KeyWizard
from relay import Stop, github_ssh, reason


def reply(name="alice", code=1):
    greeting = f"Hi {name}! You've successfully authenticated, but GitHub does not provide shell access."
    return subprocess.CompletedProcess([], code, b"", greeting.encode() + b"\r\n")


class KeySetup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="临时 用户 ")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        mock = patch.object(Path, "home", return_value=self.base)
        mock.start()
        self.addCleanup(mock.stop)

    def test_generate_resume_and_public_only(self):
        key, public = ssh_setup.generate("Alice")
        self.assertEqual(key.parent.name, "reporelay-alice")
        self.assertTrue(public.startswith("ssh-ed25519 "))
        self.assertIn("密钥", reason(key.parent, key.name, False, ""))
        if os.name != "nt":
            self.assertEqual(key.stat().st_mode & 0o077, 0)
        stamp = key.stat().st_mtime_ns
        pub = key.with_suffix(".pub")
        pub.write_text(public + " hidden comment\nsecond line")
        self.assertEqual(ssh_setup.generate("alice"), (key, public))
        self.assertEqual(key.stat().st_mtime_ns, stamp)
        _, other = ssh_setup.generate("bob")
        pub.write_text(other)
        with self.assertRaisesRegex(Stop, "不匹配"):
            ssh_setup.generate("alice")
        self.assertEqual(pub.read_text(), other)
        pub.unlink()
        with self.assertRaisesRegex(Stop, "不完整"):
            ssh_setup.generate("alice")
        self.assertEqual(key.stat().st_mtime_ns, stamp)

    def test_host_pin_and_login(self):
        pin = Path(ssh_setup.__file__).with_name("github_known_hosts")
        output = subprocess.check_output(["ssh-keygen", "-lf", str(pin)])
        self.assertIn(b"SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU", output)
        key, _ = ssh_setup.generate("alice")
        with patch("ssh_setup.invoke", return_value=reply("Alice")) as call:
            self.assertEqual(ssh_setup.verify("alice", key), "alice")
            args = call.call_args.args[0]
            self.assertEqual(args, [*github_ssh(key), "-T", "git@github.com"])
            self.assertIn("StrictHostKeyChecking=yes", args)
            self.assertIn("IdentitiesOnly=yes", args)
            self.assertIn(key.as_posix(), args)
        for result in (reply("bob"), reply("alice", 255), reply("alice/repo"),
                       subprocess.CompletedProcess([], 1, b"", b"Permission denied (publickey)."),
                       subprocess.CompletedProcess([], 255, b"", b"Host key verification failed.")):
            with patch("ssh_setup.invoke", return_value=result), self.assertRaises(Stop):
                ssh_setup.verify("alice", key)
        with patch("ssh_setup.subprocess.run", side_effect=subprocess.TimeoutExpired("ssh", 1)):
            with self.assertRaisesRegex(Stop, "超时"):
                ssh_setup.verify("alice", key)

    def test_invalid_names_missing_tools_and_repo(self):
        for invalid in ["-p", "a/b", "..", "a@b", "", "a b", "a--b", "a-"]:
            with self.assertRaises(Stop):
                ssh_setup.generate(invalid)
        with patch("ssh_setup.subprocess.run", side_effect=FileNotFoundError):
            with self.assertRaisesRegex(Stop, "OpenSSH"):
                ssh_setup.generate("alice")
        self.assertFalse(ssh_setup.key_path("alice").parent.exists())
        (self.base / ".git").mkdir()
        with self.assertRaisesRegex(Stop, "工作区"):
            ssh_setup.generate("alice")
        if os.name != "nt":
            (self.base / ".git").rmdir()
            ssh_setup.key_path("alice").parent.symlink_to(self.base)
            with self.assertRaisesRegex(Stop, "链接"):
                ssh_setup.generate("alice")

    def test_gui_account_mismatch_retry_and_cancel(self):
        gui = QApplication.instance() or QApplication([])
        gui.setStyle("Fusion")
        gui.setStyleSheet(app.CSS)
        settings = QSettings(str(self.base / "test.ini"), QSettings.IniFormat)
        window = app.Window(settings=settings)
        self.addCleanup(window.close)
        bob = self.base / "bob"
        bob.touch()
        window.accounts.replace([("bob", str(bob))])
        dlg = KeyWizard(window, app.Worker)
        dlg.show()
        self.addCleanup(dlg.close)
        def finish():
            deadline = time.monotonic() + 30
            while dlg.worker:
                gui.processEvents()
                time.sleep(.01)
                self.assertLess(time.monotonic(), deadline)
            gui.processEvents()
        dlg.login.setEditText("Alice")
        with patch("key_wizard.QApplication.clipboard") as clipboard, patch(
                "key_wizard.QDesktopServices.openUrl", return_value=False) as browser:
            dlg.create.click()
            finish()
            self.assertIn(ssh_setup.ADD_KEY_URL, dlg.status.text())
            self.assertEqual(browser.call_args.args[0].toString(), "https://github.com/settings/ssh/new")
            copied = clipboard.return_value.setText.call_args.args[0]
            self.assertTrue(copied.startswith("ssh-ed25519 "))
            self.assertEqual(copied, dlg.public.toPlainText())
            self.assertNotIn("PRIVATE KEY", copied)
            browser.return_value = True
            dlg.copy.click()
            dlg.open.click()
            self.assertEqual(browser.call_count, 2)
        self.assertNotIn("alice", window.accounts.keys)
        with patch("ssh_setup.invoke", return_value=reply("bob")):
            dlg.check.click()
            self.assertFalse(dlg.login.isEnabled())
            finish()
            self.assertIn("不符", dlg.status.text())
            self.assertNotIn("alice", Accounts(settings).keys)
        with patch("ssh_setup.invoke", return_value=reply()):
            dlg.check.click()
            finish()
            self.assertIn("配置成功", dlg.status.text())
            self.assertTrue(dlg.saved)
            self.assertEqual(Accounts(settings).keys, {"bob": str(bob), "alice": str(dlg.private)})
            if os.environ.get("WIZARD_SCREENSHOT"):
                dlg.grab().save(os.environ["WIZARD_SCREENSHOT"])
        dlg.login.setCurrentText("bob")
        self.assertEqual(dlg.private, bob)
        with patch("ssh_setup.invoke", return_value=reply("bob")), patch.object(
                window.accounts, "add_verified") as save:
            dlg.check.click()
            dlg.reject()
            finish()
            save.assert_not_called()
