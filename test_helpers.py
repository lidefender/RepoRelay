"""测试用跨平台安全删除：Windows 上 Git 松散对象为只读，先恢复写权限再重试。"""
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path


def _make_writable(path):
    os.chmod(path, os.stat(path).st_mode | stat.S_IWRITE | stat.S_IREAD)


def _retry_with_write_permission(func, path, _exc):
    _make_writable(path)
    func(path)


def remove_file(path):
    target = Path(path)
    try:
        target.unlink()
    except PermissionError:
        _make_writable(target)
        target.unlink()


def remove_tree(path):
    target = Path(path)
    if target.is_dir() and not target.is_symlink():
        if sys.version_info >= (3, 12):
            shutil.rmtree(target, onexc=_retry_with_write_permission)
        else:
            shutil.rmtree(target, onerror=_retry_with_write_permission)
    else:
        remove_file(target)


class SafeRemoveTests(unittest.TestCase):
    def test_remove_read_only_file_and_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            single = base / "object"
            single.write_bytes(b"x")
            os.chmod(single, stat.S_IREAD)
            remove_file(single)
            self.assertFalse(single.exists())

            objects = base / "repo" / ".git" / "objects" / "ab"
            objects.mkdir(parents=True)
            obj = objects / ("c" * 38)
            obj.write_bytes(b"x")
            os.chmod(obj, stat.S_IREAD)
            remove_tree(base / "repo")
            self.assertFalse((base / "repo").exists())
