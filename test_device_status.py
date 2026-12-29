"""device_status.py 单元测试：临时本地裸仓、隔离临时目录，不访问真实远端与用户仓库。"""
import json
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import device_status as ds
import relay
from relay import Identity


def cli(path, *args, check=True):
    result = subprocess.run(
        ["git", "-C", str(path), *args],
        check=check, capture_output=True, text=True, encoding="utf-8")
    return result.stdout.strip()


def init_repo(path, *, commit=True):
    path.mkdir(parents=True, exist_ok=True)
    cli(path, "init", "-b", "main")
    cli(path, "config", "user.name", "测试")
    cli(path, "config", "user.email", "test@example.invalid")
    if commit:
        (path / "base.txt").write_text("base\n", encoding="utf-8")
        cli(path, "add", "base.txt")
        cli(path, "commit", "-m", "init")


def bare_remote(base, name):
    path = base / f"{name}.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(path)],
                   check=True, capture_output=True)
    return path


def clone_of(remote, dest, *, source=None):
    subprocess.run(["git", "clone", str(source or remote), str(dest)],
                   check=True, capture_output=True)
    cli(dest, "config", "user.name", "测试")
    cli(dest, "config", "user.email", "test@example.invalid")


def commit_file(path, name, text, message="update"):
    target = path / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    cli(path, "add", name)
    cli(path, "commit", "-m", message)


def repo_fingerprint(path):
    return {
        "head": cli(path, "rev-parse", "HEAD"),
        "refs": cli(path, "for-each-ref", "--format=%(refname) %(objectname)"),
        "remote": cli(path, "config", "--get", "remote.origin.url"),
        "log": cli(path, "log", "--format=%H %s"),
        "status": subprocess.run(
            ["git", "-C", str(path), "status", "--porcelain=v1"],
            check=True, capture_output=True, text=True, encoding="utf-8").stdout,
    }


def write_seed_remote(remote, files, *, branch="main"):
    """直接向裸仓创建提交，用于写入损坏或预置快照文件。"""
    with tempfile.TemporaryDirectory() as tmp:
        seed = Path(tmp) / "seed"
        cli(Path(tmp), "init", "-b", branch, str(seed))
        cli(seed, "config", "user.name", "测试")
        cli(seed, "config", "user.email", "test@example.invalid")
        for rel, content in files.items():
            target = seed / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                target.write_bytes(content)
            else:
                target.write_text(content, encoding="utf-8")
        cli(seed, "add", ".")
        cli(seed, "commit", "-m", "seed snapshot remote")
        cli(seed, "remote", "add", "origin", str(remote))
        cli(seed, "push", "origin", f"HEAD:refs/heads/{branch}")


def snapshot_blob(remote, rel_path, branch="main"):
    return subprocess.run(
        ["git", "-C", str(remote), "show", f"{branch}:{rel_path}"],
        check=True, capture_output=True).stdout.decode("utf-8")


class MemorySettings:
    def __init__(self):
        self.data = {}
        self.synced = 0

    def value(self, key, default=""):
        return self.data.get(key, default)

    def setValue(self, key, value):
        self.data[key] = value

    def sync(self):
        self.synced += 1


class DeviceStatusCoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.t0 = datetime(2026, 12, 27, 10, 0, 0, tzinfo=timezone.utc)

    def make_pair(self):
        """返回业务裸远端、两个设备的业务仓库克隆及 A/B 设备快照配置。"""
        biz = bare_remote(self.base, "biz")
        seed = self.base / "seed"
        init_repo(seed)
        cli(seed, "remote", "add", "origin", str(biz))
        cli(seed, "push", "-u", "origin", "main")
        ws_a = self.base / "设备A"
        ws_b = self.base / "设备B"
        ws_a.mkdir()
        ws_b.mkdir()
        repo_a = ws_a / "项目一"
        repo_b = ws_b / "项目一"
        clone_of(biz, repo_a)
        clone_of(biz, repo_b)
        snap = bare_remote(self.base, "snapshots")
        settings_a = ds.DeviceSettings(
            enabled=True, remote=str(snap), branch="main", directory="devices",
            device_id="devicea0000000001", device_name="设备A", expiry_seconds=86400)
        settings_b = ds.DeviceSettings(
            enabled=True, remote=str(snap), branch="main", directory="devices",
            device_id="deviceb0000000002", device_name="设备B", expiry_seconds=86400)
        return {
            "biz": biz, "snap": snap, "seed": seed,
            "ws_a": ws_a, "ws_b": ws_b, "repo_a": repo_a, "repo_b": repo_b,
            "settings_a": settings_a, "settings_b": settings_b,
            "store_a": self.base / "store-a", "store_b": self.base / "store-b",
        }

    # ---------- 状态模型与本机远端实测 ----------

    def test_measure_status_dimensions_and_last_verified(self):
        pair = self.make_pair()
        repo = pair["repo_a"]

        # 已同步 + 最后核验时间更新
        first = ds.measure_repo(repo, now=self.t0)
        self.assertEqual(first.status, ds.STATUS_SYNCED)
        self.assertFalse(first.is_risk)
        self.assertTrue(first.verified_at.endswith("Z"))
        later = ds.measure_repo(repo, now=self.t0 + timedelta(seconds=45))
        self.assertEqual(later.verified_at, "2026-12-27T10:00:45Z")
        self.assertNotEqual(first.verified_at, later.verified_at)

        # 本机未提交：已修改 + 未跟踪，计数只保留数量
        (repo / "base.txt").write_text("changed\n", encoding="utf-8")
        (repo / "secret_file_name.txt").write_text("SECRET_TOKEN\n", encoding="utf-8")
        dirty = ds.measure_repo(repo, now=self.t0)
        self.assertEqual(dirty.status, ds.STATUS_DIRTY)
        self.assertTrue(dirty.dirty)
        self.assertEqual(dirty.dirty_count, 2)
        self.assertNotIn("secret_file_name.txt", repr(dirty))
        self.assertIn("未提交", dirty.reason)
        cli(repo, "checkout", "--", "base.txt")
        (repo / "secret_file_name.txt").unlink()

        # 待推送
        commit_file(repo, "ahead.txt", "ahead\n")
        ahead = ds.measure_repo(pair["repo_b"], now=self.t0)  # B 仍同步
        self.assertEqual(ahead.status, ds.STATUS_SYNCED)

        # 待拉取：另一克隆推送后，本地测量
        updater = self.base / "updater"
        clone_of(pair["biz"], updater)
        commit_file(updater, "behind.txt", "remote\n")
        cli(updater, "push", "origin", "main")
        behind = ds.measure_repo(pair["repo_b"], now=self.t0)
        self.assertEqual(behind.status, ds.STATUS_BEHIND)
        self.assertEqual((behind.ahead, behind.behind), (0, 1))
        self.assertIn("待拉取", behind.summary)

        # 分叉：A 本地领先且远端领先
        cli(pair["repo_a"], "fetch", "origin", "main")
        diverged = ds.measure_repo(pair["repo_a"], now=self.t0)
        self.assertEqual(diverged.status, ds.STATUS_DIVERGED)
        self.assertTrue(diverged.diverged)
        self.assertGreaterEqual(diverged.ahead, 1)
        self.assertGreaterEqual(diverged.behind, 1)
        self.assertIn("分叉", diverged.reason)

    def test_measure_conflict_and_merge_pending(self):
        base = self.base
        remote = bare_remote(base, "conflict")
        seed = base / "seed"
        init_repo(seed)
        (seed / "shared.txt").write_text("base\n", encoding="utf-8")
        cli(seed, "add", "shared.txt")
        cli(seed, "commit", "-m", "shared")
        cli(seed, "remote", "add", "origin", str(remote))
        cli(seed, "push", "-u", "origin", "main")
        local = base / "local"
        other = base / "other"
        clone_of(remote, local)
        clone_of(remote, other)
        (local / "shared.txt").write_text("local\n", encoding="utf-8")
        cli(local, "commit", "-am", "local")
        (other / "shared.txt").write_text("remote\n", encoding="utf-8")
        cli(other, "commit", "-am", "remote")
        cli(other, "push", "origin", "main")
        cli(local, "fetch", "origin", "main")
        merge = subprocess.run(["git", "-C", str(local), "merge", "FETCH_HEAD"],
                               capture_output=True, text=True, encoding="utf-8")
        self.assertNotEqual(merge.returncode, 0)
        self.assertTrue((local / ".git" / "MERGE_HEAD").is_file())

        conflict = ds.measure_repo(local, now=self.t0)
        self.assertEqual(conflict.status, ds.STATUS_CONFLICT)
        self.assertTrue(conflict.conflict)
        self.assertTrue(conflict.is_risk)
        self.assertIn("冲突", conflict.reason)

        # 解决冲突但未提交：MERGE_HEAD 仍存在，按 CONTEXT 不是冲突
        (local / "shared.txt").write_text("resolved\n", encoding="utf-8")
        cli(local, "add", "shared.txt")
        pending = ds.measure_repo(local, now=self.t0)
        self.assertEqual(pending.status, ds.STATUS_UNKNOWN)
        self.assertFalse(pending.conflict)
        self.assertIn("合并待提交", pending.reason)
        self.assertIn("合并待提交", pending.summary)

        # 完成合并后恢复为待推送或已同步
        cli(local, "-c", "core.editor=true", "merge", "--continue")
        done = ds.measure_repo(local, now=self.t0)
        self.assertIn(done.status, (ds.STATUS_AHEAD, ds.STATUS_SYNCED, ds.STATUS_DIVERGED))

    def test_measure_unknown_sources_and_no_stale_reuse(self):
        base = self.base
        # 无远端
        no_remote = base / "无远端"
        init_repo(no_remote)
        state = ds.measure_repo(no_remote, now=self.t0)
        self.assertEqual(state.status, ds.STATUS_UNKNOWN)
        self.assertTrue(state.repo_key.startswith("path-sha256:"))
        self.assertIn("请配置上游分支或 origin", state.reason)

        # 游离 HEAD
        remote = bare_remote(base, "detached")
        seed = base / "seed2"
        init_repo(seed)
        cli(seed, "remote", "add", "origin", str(remote))
        cli(seed, "push", "-u", "origin", "main")
        detached = base / "detached"
        clone_of(remote, detached)
        cli(detached, "checkout", "--detach", "HEAD")
        state = ds.measure_repo(detached, now=self.t0)
        self.assertEqual(state.status, ds.STATUS_UNKNOWN)
        self.assertIn("游离 HEAD", state.reason)

        # 远端不可达：先同步再失败，不能沿用旧值冒充已同步
        broken = base / "broken"
        clone_of(remote, broken)
        good = ds.measure_repo(broken, now=self.t0)
        self.assertEqual(good.status, ds.STATUS_SYNCED)
        cli(broken, "remote", "set-url", "origin", str(base / "missing-remote.git"))
        bad = ds.measure_repo(broken, now=self.t0 + timedelta(seconds=10))
        self.assertEqual(bad.status, ds.STATUS_UNKNOWN)
        self.assertIn("远端核验失败", bad.reason)
        self.assertIn("未沿用旧值", bad.reason)
        self.assertNotEqual(bad.verified_at, good.verified_at)

        # 进行中的 Git 操作（index.lock）
        locked_remote = bare_remote(base, "locked")
        seed_locked = base / "seed-locked"
        init_repo(seed_locked)
        cli(seed_locked, "remote", "add", "origin", str(locked_remote))
        cli(seed_locked, "push", "-u", "origin", "main")
        locked = base / "locked"
        clone_of(locked_remote, locked)
        (locked / ".git" / "index.lock").write_text("lock", encoding="utf-8")
        state = ds.measure_repo(locked, now=self.t0)
        self.assertEqual(state.status, ds.STATUS_UNKNOWN)
        self.assertIn("Git 操作未结束", state.reason)

    def test_measure_unborn_empty_and_remote_branch_deleted(self):
        base = self.base
        # 空远端 + 空本地 = 已同步
        empty_remote = bare_remote(base, "empty")
        local = base / "local-empty"
        cli(base, "init", "-b", "main", str(local))
        cli(local, "config", "user.name", "测试")
        cli(local, "config", "user.email", "test@example.invalid")
        cli(local, "remote", "add", "origin", str(empty_remote))
        state = ds.measure_repo(local, now=self.t0)
        self.assertEqual(state.status, ds.STATUS_SYNCED)
        self.assertIn("空仓库", state.summary)

        # 空本地 + 非空远端 = 待拉取
        remote = bare_remote(base, "unborn")
        seed = base / "seed-unborn"
        init_repo(seed)
        cli(seed, "remote", "add", "origin", str(remote))
        cli(seed, "push", "-u", "origin", "main")
        fresh = base / "fresh"
        cli(base, "init", "-b", "main", str(fresh))
        cli(fresh, "config", "user.name", "测试")
        cli(fresh, "config", "user.email", "test@example.invalid")
        cli(fresh, "remote", "add", "origin", str(remote))
        state = ds.measure_repo(fresh, now=self.t0)
        self.assertEqual(state.status, ds.STATUS_BEHIND)
        self.assertEqual((state.ahead, state.behind), (0, 1))

        # 远端分支被删除：按待推送（远端尚无该分支）处理
        clone_local = base / "deleted-branch"
        clone_of(remote, clone_local)
        cli(remote, "update-ref", "-d", "refs/heads/main")
        state = ds.measure_repo(clone_local, now=self.t0)
        self.assertEqual(state.status, ds.STATUS_AHEAD)
        self.assertGreaterEqual(state.ahead, 1)
        self.assertIn("远端尚无该分支", state.summary)

    def test_measure_no_fetch_is_local_only_and_never_synced(self):
        pair = self.make_pair()
        repo = pair["repo_a"]
        with patch.object(relay, "fetch", side_effect=AssertionError("不应发起网络请求")):
            clean = ds.measure_repo(repo, now=self.t0, fetch=False)
            self.assertEqual(clean.status, ds.STATUS_UNKNOWN)
            self.assertFalse(clean.verified_remote)
            self.assertIn("未开启", clean.reason)
            (repo / "new.txt").write_text("new\n", encoding="utf-8")
            dirty = ds.measure_repo(repo, now=self.t0, fetch=False)
            self.assertEqual(dirty.status, ds.STATUS_DIRTY)
            self.assertFalse(dirty.verified_remote)
            self.assertIn("未核验远端", dirty.summary)
            measurement = ds.measure_workspace(pair["ws_a"], now=self.t0, fetch=False)
        self.assertEqual(len(measurement.repos), 1)
        overview = ds.build_overview(
            ds.DeviceSettings(enabled=False), measurement.repos, now=self.t0)
        self.assertEqual(overview.state, ds.DEVICE_DISABLED)
        self.assertEqual(overview.rows[0].source, ds.SOURCE_LOCAL)
        self.assertFalse(overview.rows[0].realtime)
        self.assertNotEqual(overview.rows[0].status, ds.STATUS_SYNCED)

    # ---------- 配置 ----------

    def test_device_settings_load_save_validate(self):
        mem = MemorySettings()
        loaded = ds.DeviceSettings.load(mem)
        self.assertFalse(loaded.enabled)
        self.assertEqual(loaded.expiry_seconds, ds.DEFAULT_EXPIRY_SECONDS)
        self.assertEqual(loaded.branch, "main")
        self.assertEqual(loaded.directory, "devices")

        # 禁用允许空远端并保留未知字段
        base_settings = ds.DeviceSettings(
            enabled=False, remote="", branch="main", directory="devices",
            device_id="abcdef0123456789", device_name="办公室", expiry_seconds=3600,
            extra={"future_field": {"x": 1}})
        base_settings.save(mem)
        self.assertEqual(mem.synced, 1)
        reloaded = ds.DeviceSettings.load(mem)
        self.assertEqual(reloaded.device_name, "办公室")
        self.assertEqual(reloaded.expiry_seconds, 3600)
        self.assertEqual(reloaded.extra, {"future_field": {"x": 1}})
        # 禁用时不生成设备 ID
        self.assertEqual(reloaded.ensure_device().device_id, "abcdef0123456789")
        blank_disabled = ds.DeviceSettings(enabled=False)
        self.assertEqual(blank_disabled.ensure_device().device_id, "")

        # 启用必须填写远端
        enabled_empty = ds.DeviceSettings(enabled=True, remote="")
        with self.assertRaisesRegex(ds.DeviceSettingsError, "尚未填写快照远端"):
            enabled_empty.normalized()
        with self.assertRaisesRegex(ds.DeviceSettingsError, "尚未填写快照远端"):
            enabled_empty.ensure_device()

        # 启用且 ID 为空时生成匿名 ID 与默认设备名
        generated = ds.DeviceSettings(enabled=True, remote=str(self.base / "snap")).ensure_device()
        self.assertRegex(generated.device_id, r"^[a-f0-9]{16}$")
        self.assertEqual(generated.device_name, f"设备-{generated.device_id[:6]}")

        # 非法字段拒绝
        for kwargs, regex in [
            ({"branch": "bad branch"}, "分支名"),
            ({"branch": "../evil"}, "分支名"),
            ({"branch": "-dash"}, "分支名"),
            ({"directory": "../escape"}, "目录"),
            ({"directory": "/abs"}, "目录"),
            ({"directory": "a\\b"}, "目录"),
            ({"expiry_seconds": 0}, "过期阈值"),
            ({"expiry_seconds": True}, "过期阈值"),
            ({"device_id": "../evil"}, "设备 ID"),
            ({"device_name": "x" * 81}, "设备名"),
            ({"device_name": "a\nb"}, "设备名"),
        ]:
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesRegex(ds.DeviceSettingsError, regex):
                    ds.DeviceSettings(enabled=False, **kwargs).normalized(require_enabled=False)

        # 损坏 JSON / 非法类型安全回退
        mem.data[ds.SETTINGS_KEY] = "{not json"
        broken = ds.DeviceSettings.load(mem)
        self.assertFalse(broken.enabled)
        self.assertIn("格式无效", broken.last_error)
        mem.data[ds.SETTINGS_KEY] = json.dumps({
            "enabled": "yes", "remote": 123, "branch": "dev", "directory": "devices",
            "device_id": "../bad", "device_name": "ok", "expiry_seconds": True,
            "kept": "value"})
        partial = ds.DeviceSettings.load(mem)
        self.assertFalse(partial.enabled)
        self.assertEqual(partial.remote, "")
        self.assertEqual(partial.branch, "dev")
        self.assertEqual(partial.device_id, "")
        self.assertEqual(partial.expiry_seconds, ds.DEFAULT_EXPIRY_SECONDS)
        self.assertEqual(partial.extra, {"kept": "value"})
        self.assertIn("部分无效", partial.last_error)

    def test_repo_key_and_time_helpers(self):
        self.assertEqual(ds.repo_key("git@github.com:Alice/Demo.git"), "github:alice/demo")
        self.assertEqual(ds.repo_key("https://github.com/alice/demo"), "github:alice/demo")
        self.assertEqual(ds.repo_key("ssh://git@ssh.github.com:443/alice/demo.git"), "github:alice/demo")
        hashed = ds.repo_key("https://user:secretpass@example.com/team/repo.git")
        self.assertTrue(hashed.startswith("remote-sha256:"))
        self.assertNotIn("secretpass", hashed)
        self.assertNotIn("example.com", hashed)
        plain_hashed = ds.repo_key("https://example.com/team/repo.git")
        # 带凭据与不带凭据的同地址归一为同一键，且绝不泄露凭据
        self.assertEqual(hashed, plain_hashed)
        same_remote = ds.repo_key("https://example.com/team/repo.git/")
        self.assertEqual(plain_hashed, same_remote)
        no_remote = ds.repo_key("", self.base / "local-repo")
        self.assertTrue(no_remote.startswith("path-sha256:"))
        self.assertNotIn(str(self.base), no_remote)

        self.assertEqual(ds.parse_utc("2026-12-27T10:00:00Z").isoformat(), "2026-12-27T10:00:00+00:00")
        self.assertEqual(ds.parse_utc("2026-12-27T18:00:00+08:00").isoformat(), "2026-12-27T10:00:00+00:00")
        with self.assertRaises(ValueError):
            ds.parse_utc("2026-12-27T10:00:00")
        with self.assertRaises(ValueError):
            ds.parse_utc("not-a-time")
        self.assertEqual(ds.suggested_preview_mode(ds.STATUS_DIRTY), "snapshot")
        self.assertEqual(ds.suggested_preview_mode(ds.STATUS_AHEAD), "push")
        for status in (ds.STATUS_BEHIND, ds.STATUS_DIVERGED, ds.STATUS_CONFLICT, ds.STATUS_UNKNOWN):
            self.assertEqual(ds.suggested_preview_mode(status), "sync")

    # ---------- 双设备 + 隔离快照远端 ----------

    def test_two_devices_isolated_remote_and_sources(self):
        pair = self.make_pair()
        before_a = repo_fingerprint(pair["repo_a"])
        before_b_biz = cli(pair["biz"], "for-each-ref", "--format=%(refname) %(objectname)")

        states_a = ds.measure_workspace(
            pair["ws_a"], identity_for=lambda p: "", now=self.t0).repos
        self.assertEqual([s.status for s in states_a], [ds.STATUS_SYNCED])
        reported = ds.report_snapshot(
            pair["settings_a"], states_a, workdir=pair["store_a"],
            protected_remotes=[pair["biz"]],
            protected_paths=[pair["ws_a"], pair["ws_b"]], now=self.t0)
        self.assertTrue(reported.ok, reported.message)
        self.assertEqual(reported.state, ds.DEVICE_OK)

        # 快照远端独立于业务远端
        self.assertTrue(cli(pair["snap"], "ls-tree", "-r", "--name-only", "main"))
        tree = cli(pair["snap"], "ls-tree", "-r", "--name-only", "main")
        self.assertEqual(tree, "devices/devicea0000000001.json")
        self.assertNotIn("devices/", cli(pair["biz"], "ls-tree", "-r", "--name-only", "main", check=False))
        self.assertEqual(
            cli(pair["biz"], "for-each-ref", "--format=%(refname) %(objectname)"), before_b_biz)

        # B 本地产生待推送，采集后同时看到 A 的设备最后上报与自己的远端实测
        commit_file(pair["repo_b"], "b-local.txt", "local\n")
        states_b = ds.measure_workspace(
            pair["ws_b"], identity_for=lambda p: "", now=self.t0 + timedelta(seconds=30)).repos
        self.assertEqual(states_b[0].status, ds.STATUS_AHEAD)
        overview = ds.collect_overview(
            pair["settings_b"], states_b, workdir=pair["store_b"],
            protected_remotes=[pair["biz"]],
            protected_paths=[pair["ws_a"], pair["ws_b"]],
            now=self.t0 + timedelta(seconds=60))
        self.assertTrue(overview.enabled)
        self.assertEqual(overview.state, ds.DEVICE_OK)
        self.assertIn("设备最后上报", overview.message)
        self.assertIn("非实时", overview.message)

        local_rows = [r for r in overview.rows if r.is_local]
        other_rows = [r for r in overview.rows if not r.is_local]
        self.assertEqual(len(local_rows), 1)
        self.assertEqual(len(other_rows), 1)
        local = local_rows[0]
        self.assertEqual(local.source, ds.SOURCE_LIVE)
        self.assertEqual(local.source_label, "远端实测")
        self.assertTrue(local.realtime)
        self.assertEqual(local.device_id, pair["settings_b"].device_id)
        self.assertEqual(local.status, ds.STATUS_AHEAD)
        self.assertEqual(local.repo_path, pair["repo_b"])
        self.assertEqual(local.last_verified, "2026-12-27T10:00:30Z")
        self.assertEqual(local.reported_at, "")

        other = other_rows[0]
        self.assertEqual(other.source, ds.SOURCE_REPORTED)
        self.assertEqual(other.source_label, "设备最后上报")
        self.assertFalse(other.realtime)
        self.assertEqual(other.device_name, "设备A")
        self.assertEqual(other.device_id, "devicea0000000001")
        self.assertEqual(other.status, ds.STATUS_SYNCED)
        self.assertFalse(other.is_risk)
        self.assertEqual(other.reported_at, "2026-12-27T10:00:00Z")
        self.assertEqual(other.last_verified, "2026-12-27T10:00:00Z")
        self.assertIn("非实时状态", other.reason)
        self.assertIsNone(other.repo_path)

        # 业务仓库分支、远端配置、HEAD、历史与工作区内容未变
        self.assertEqual(repo_fingerprint(pair["repo_a"]), before_a)
        self.assertEqual(cli(pair["biz"], "for-each-ref", "--format=%(refname) %(objectname)"),
                         before_b_biz)

    def test_disabled_has_no_network_or_snapshot_writes(self):
        pair = self.make_pair()
        disabled = ds.DeviceSettings(enabled=False)
        states = ds.measure_workspace(pair["ws_a"], now=self.t0, fetch=False).repos
        with patch.object(ds, "SnapshotStore", side_effect=AssertionError("未开启不得创建存储")):
            publish = ds.report_snapshot(disabled, states, workdir=pair["store_a"], now=self.t0)
            overview = ds.collect_overview(disabled, states, workdir=pair["store_a"], now=self.t0)
        self.assertFalse(publish.ok)
        self.assertEqual(publish.state, ds.DEVICE_DISABLED)
        self.assertIn("未开启", publish.message)
        self.assertFalse(overview.enabled)
        self.assertEqual(overview.state, ds.DEVICE_DISABLED)
        self.assertIn("未开启", overview.message)
        self.assertFalse(pair["store_a"].exists())
        self.assertEqual(cli(pair["snap"], "for-each-ref"), "")
        self.assertTrue(all(row.source != ds.SOURCE_REPORTED for row in overview.rows))
        other = [d for d in overview.devices if not d.is_local][0]
        self.assertEqual(other.state, ds.DEVICE_DISABLED)
        self.assertIn("其他设备状态未知", overview.message)

    def test_offline_empty_and_invalid_semantics(self):
        pair = self.make_pair()
        states = ds.measure_workspace(pair["ws_a"], now=self.t0).repos

        # 离线：远端路径不存在
        offline_settings = ds.DeviceSettings(
            enabled=True, remote=str(self.base / "missing.git"), branch="main",
            directory="devices", device_id="offline000000001", device_name="离线设备")
        offline = ds.collect_overview(
            offline_settings, states, workdir=self.base / "store-offline", now=self.t0)
        self.assertEqual(offline.state, ds.DEVICE_OFFLINE)
        self.assertIn("无法访问设备快照远端", offline.message)
        self.assertTrue(all(not (r.source == ds.SOURCE_REPORTED and r.status == ds.STATUS_SYNCED)
                            for r in offline.rows))
        other = [d for d in offline.devices if not d.is_local][0]
        self.assertEqual(other.state, ds.DEVICE_OFFLINE)

        # 空存储：空裸仓
        empty_settings = ds.DeviceSettings(
            enabled=True, remote=str(pair["snap"]), branch="main",
            directory="devices", device_id="empty00000000001", device_name="空设备")
        empty = ds.collect_overview(
            empty_settings, states, workdir=self.base / "store-empty", now=self.t0)
        self.assertEqual(empty.state, ds.DEVICE_EMPTY)
        self.assertIn("暂无", empty.message)
        self.assertTrue(all(r.is_local for r in empty.rows))

        # 配置无效：快照远端不能等于业务远端
        bad_remote_settings = ds.DeviceSettings(
            enabled=True, remote=str(pair["biz"]), branch="main",
            directory="devices", device_id="bad0000000000001", device_name="无效设备")
        before = cli(pair["biz"], "for-each-ref", "--format=%(refname) %(objectname)")
        store = ds.SnapshotStore(
            bad_remote_settings, self.base / "store-bad", protected_remotes=[pair["biz"]],
            protected_paths=[pair["ws_a"]])
        publish = store.publish(
            ds.DeviceSnapshot.from_states([], device_id="bad0000000000001", device_name="无效设备"))
        self.assertFalse(publish.ok)
        self.assertEqual(publish.state, ds.DEVICE_INVALID)
        self.assertIn("不能与业务代码远端相同", publish.message)
        self.assertEqual(cli(pair["biz"], "for-each-ref", "--format=%(refname) %(objectname)"), before)
        self.assertFalse((self.base / "store-bad").exists())

        # 缓存目录不得位于工作区或业务仓库内、不得是已有工作仓库
        inside = ds.SnapshotStore(
            empty_settings, pair["ws_a"] / "cache", protected_paths=[pair["ws_a"]])
        result = inside.pull()
        self.assertEqual(result.state, ds.DEVICE_INVALID)
        self.assertIn("不能位于工作区或业务仓库内", result.message)
        work_repo = ds.SnapshotStore(empty_settings, pair["repo_a"])
        result = work_repo.pull()
        self.assertEqual(result.state, ds.DEVICE_INVALID)
        self.assertIn("已有工作仓库", result.message)

    def test_expired_and_single_repo_stale_semantics(self):
        pair = self.make_pair()
        states_a = ds.measure_workspace(pair["ws_a"], now=self.t0).repos
        self.assertTrue(ds.report_snapshot(
            pair["settings_a"], states_a, workdir=pair["store_a"],
            protected_remotes=[pair["biz"]], protected_paths=[pair["ws_a"]],
            now=self.t0).ok)

        # 恰好等于阈值不算过期
        boundary = self.t0 + timedelta(seconds=86400)
        overview = ds.collect_overview(
            pair["settings_b"], [], workdir=pair["store_b"], now=boundary,
            protected_remotes=[pair["biz"]], protected_paths=[pair["ws_b"]])
        reported = [r for r in overview.rows if r.source == ds.SOURCE_REPORTED]
        self.assertEqual(len(reported), 1)
        self.assertEqual(reported[0].status, ds.STATUS_SYNCED)
        self.assertFalse(reported[0].expired)

        # 超过阈值：过期/未知，保留最后上报时间与来源，绝不显示为已同步
        expired_at = self.t0 + timedelta(seconds=86401)
        overview = ds.collect_overview(
            pair["settings_b"], [], workdir=pair["store_b"], now=expired_at,
            protected_remotes=[pair["biz"]], protected_paths=[pair["ws_b"]])
        self.assertEqual(overview.state, ds.DEVICE_PARTIAL)
        reported = [r for r in overview.rows if r.source == ds.SOURCE_REPORTED]
        self.assertEqual(len(reported), 1)
        row = reported[0]
        self.assertEqual(row.status, ds.STATUS_UNKNOWN)
        self.assertTrue(row.expired)
        self.assertEqual(row.status_label, "未知（已过期）")
        self.assertEqual(row.source_label, "设备最后上报")
        self.assertEqual(row.reported_at, "2026-12-27T10:00:00Z")
        self.assertEqual(row.last_verified, "2026-12-27T10:00:00Z")
        self.assertIn("已过期", row.reason)
        self.assertIn("不能视为实时状态", row.reason)
        self.assertTrue(row.is_risk)
        self.assertNotEqual(row.status, ds.STATUS_SYNCED)
        stale_device = [d for d in overview.devices if not d.is_local][0]
        self.assertEqual(stale_device.state, ds.DEVICE_STALE)
        self.assertIn("过期", overview.message)

        # 自定义过期阈值
        short = ds.DeviceSettings(
            enabled=True, remote=str(pair["snap"]), branch="main", directory="devices",
            device_id="deviceb0000000002", device_name="设备B", expiry_seconds=60)
        overview = ds.collect_overview(
            short, [], workdir=pair["store_b"], now=self.t0 + timedelta(seconds=120),
            protected_remotes=[pair["biz"]], protected_paths=[pair["ws_b"]])
        self.assertTrue(all(r.status != ds.STATUS_SYNCED for r in overview.rows if not r.is_local))

        # 快照新鲜但单仓 verified_at 过期 -> 单行过期/未知
        fresh_at = self.t0 + timedelta(hours=30)
        snapshot = ds.DeviceSnapshot(
            device_id="devicestale00001", device_name="旧核验设备",
            generated_at=ds.utc_now_iso(fresh_at),
            repos=(ds.RepoState(
                repo_key="github:alice/old", branch="main", status=ds.STATUS_SYNCED,
                verified_at=ds.utc_now_iso(self.t0), summary="与远端一致，本地干净"),))
        snap_store_other = ds.SnapshotStore(
            ds.DeviceSettings(
                enabled=True, remote=str(pair["snap"]), branch="main", directory="devices",
                device_id="devicestale00001", device_name="旧核验设备"),
            self.base / "store-other")
        self.assertTrue(snap_store_other.publish(snapshot).ok)
        other_overview = ds.collect_overview(
            pair["settings_b"], [], workdir=pair["store_b"], now=fresh_at + timedelta(seconds=1),
            protected_remotes=[pair["biz"]], protected_paths=[pair["ws_b"]])
        stale_rows = [r for r in other_overview.rows
                      if r.source == ds.SOURCE_REPORTED and r.device_name == "旧核验设备"]
        self.assertEqual(len(stale_rows), 1)
        self.assertEqual(stale_rows[0].status, ds.STATUS_UNKNOWN)
        self.assertTrue(stale_rows[0].expired)
        self.assertIn("最后核验时间已超过", stale_rows[0].reason)

    def test_auth_failure_and_corrupted_snapshot(self):
        pair = self.make_pair()
        states = ds.measure_workspace(pair["ws_a"], now=self.t0).repos

        # 授权失败：失效 Identity，不落盘 token，原因不泄露私钥路径
        bad_identity = Identity("alice", str(self.base / "missing_private_key_file"), frozenset(), github=True)
        with patch.object(ds, "SnapshotStore", wraps=ds.SnapshotStore):
            publish = ds.report_snapshot(
                pair["settings_a"], states, key=bad_identity, workdir=pair["store_a"],
                protected_remotes=[pair["biz"]], protected_paths=[pair["ws_a"]])
        self.assertFalse(publish.ok)
        self.assertEqual(publish.state, ds.DEVICE_AUTH_FAILED)
        self.assertIn("授权失败", publish.message)
        self.assertIn("未保存任何 token", publish.message)
        self.assertNotIn("missing_private_key_file", publish.message)
        self.assertFalse(pair["store_a"].exists())

        overview = ds.collect_overview(
            pair["settings_a"], states, key=bad_identity, workdir=pair["store_a"],
            protected_remotes=[pair["biz"]], protected_paths=[pair["ws_a"]])
        self.assertEqual(overview.state, ds.DEVICE_AUTH_FAILED)
        self.assertIn("授权失败", overview.message)
        self.assertEqual(cli(pair["snap"], "for-each-ref"), "")
        self.assertTrue(all(r.source != ds.SOURCE_REPORTED for r in overview.rows))

        unconfigured = Identity("bob", "", frozenset(), github=True)
        result = ds.SnapshotStore(pair["settings_a"], self.base / "store-bob").pull(key=unconfigured)
        self.assertEqual(result.state, ds.DEVICE_AUTH_FAILED)
        self.assertIn("授权失败", result.message)

        # 损坏快照：多个坏文件不中断正常设备读取
        good = ds.DeviceSnapshot.from_states(
            [ds.RepoState(repo_key="github:alice/good", branch="main", status=ds.STATUS_SYNCED,
                          verified_at=ds.utc_now_iso(self.t0))],
            device_id="gooddevice000001", device_name="正常设备", now=self.t0)
        files = {
            "devices/badjson.json": "{not json",
            "devices/badversion.json": json.dumps({"version": 2, "device": {"id": "badversion000001", "name": "旧版本"}, "generated_at": ds.utc_now_iso(self.t0), "repos": []}),
            "devices/mismatchid00001.json": json.dumps(good.to_dict()).replace("gooddevice000001", "otherdevice00001"),
            "devices/gooddevice000001.json": good.to_json(),
            "README.txt": "keep\n",
        }
        # json.dumps 中的替换会同时改 device id，但文件名不匹配应判损坏
        corrupt_remote = bare_remote(self.base, "corrupt")
        write_seed_remote(corrupt_remote, files)

        corrupt_settings = ds.DeviceSettings(
            enabled=True, remote=str(corrupt_remote), branch="main", directory="devices",
            device_id="deviceb0000000002", device_name="设备B")
        store_b = ds.SnapshotStore(corrupt_settings, self.base / "store-corrupt")
        pull = store_b.pull()
        self.assertTrue(pull.ok)
        self.assertEqual(len(pull.snapshots), 1)
        self.assertEqual(pull.snapshots[0].device_id, "gooddevice000001")
        self.assertEqual(len(pull.errors), 3)
        self.assertTrue(all("格式无效" in err.message or "不一致" in err.message for err in pull.errors))

        overview = ds.collect_overview(
            corrupt_settings, [], workdir=self.base / "store-corrupt",
            protected_remotes=[pair["biz"]], protected_paths=[pair["ws_b"]], now=self.t0)
        self.assertEqual(overview.state, ds.DEVICE_PARTIAL)
        corrupted = [d for d in overview.devices if d.state == ds.DEVICE_CORRUPTED]
        self.assertEqual(len(corrupted), 3)
        placeholders = [r for r in overview.rows if r.repo_key.startswith("snapshot-error:")]
        self.assertEqual(len(placeholders), 3)
        for row in placeholders:
            self.assertEqual(row.status, ds.STATUS_UNKNOWN)
            self.assertEqual(row.source, ds.SOURCE_REPORTED)
            self.assertIn("读取设备快照失败", row.reason)
            self.assertIn("不视为已同步", row.reason)
            self.assertTrue(row.is_risk)
        good_rows = [r for r in overview.rows if r.device_id == "gooddevice000001"]
        self.assertEqual(len(good_rows), 1)
        self.assertEqual(good_rows[0].status, ds.STATUS_SYNCED)
        self.assertEqual(good_rows[0].source, ds.SOURCE_REPORTED)
        # 坏快照不得显示为已同步
        self.assertTrue(all(r.device_id == "gooddevice000001" or r.status != ds.STATUS_SYNCED
                            for r in overview.rows if r.source == ds.SOURCE_REPORTED))

    def test_future_snapshot_timestamp_marked_corrupted(self):
        pair = self.make_pair()
        future = self.t0 + timedelta(hours=2)
        snap_store = ds.SnapshotStore(pair["settings_a"], pair["store_a"])
        future_snapshot = ds.DeviceSnapshot.from_states(
            [ds.RepoState(repo_key="github:alice/x", branch="main", status=ds.STATUS_SYNCED,
                          verified_at=ds.utc_now_iso(future))],
            device_id=pair["settings_a"].device_id,
            device_name=pair["settings_a"].device_name, now=future)
        result = snap_store.publish(future_snapshot)
        self.assertTrue(result.ok, result.message)
        overview = ds.collect_overview(
            pair["settings_b"], [], workdir=pair["store_b"], now=self.t0)
        self.assertEqual(overview.state, ds.DEVICE_PARTIAL)
        row = [r for r in overview.rows if r.source == ds.SOURCE_REPORTED][0]
        self.assertEqual(row.status, ds.STATUS_UNKNOWN)
        self.assertIn("晚于本机时间", row.reason)
        self.assertNotEqual(row.status, ds.STATUS_SYNCED)

    # ---------- 快照编解码与最小化 ----------

    def test_snapshot_format_validation(self):
        state = ds.RepoState(
            repo_key="github:alice/demo", branch="main", status=ds.STATUS_AHEAD,
            ahead=2, verified_at=ds.utc_now_iso(self.t0))
        snapshot = ds.DeviceSnapshot.from_states(
            [state], device_id="abcdef0123456789", device_name="办公室",
            now=self.t0)
        data = snapshot.to_dict()
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["generated_at"], "2026-12-27T10:00:00Z")
        self.assertEqual(data["repos"][0]["summary"], "待推送 2 个提交")
        roundtrip = ds.DeviceSnapshot.from_dict(json.loads(snapshot.to_json()))
        self.assertEqual(roundtrip.device_id, "abcdef0123456789")
        self.assertEqual(roundtrip.repos[0].status, ds.STATUS_AHEAD)

        def mutate(mutator):
            cloned = json.loads(json.dumps(data))
            mutator(cloned)
            return cloned

        bad_cases = [
            mutate(lambda d: d.update(version=2)),
            mutate(lambda d: d.update(version=True)),
            mutate(lambda d: d.pop("device")),
            mutate(lambda d: d["device"].update(id="../evil")),
            mutate(lambda d: d["device"].update(name="")),
            mutate(lambda d: d.update(generated_at="2026-12-27T10:00:00")),
            mutate(lambda d: d.update(generated_at="bad")),
            mutate(lambda d: d["repos"][0].update(status="bogus")),
            mutate(lambda d: d["repos"][0].update(dirty_count=True)),
            mutate(lambda d: d["repos"][0].update(ahead=-1)),
            mutate(lambda d: d["repos"][0].update(verified_at="2026-12-27T10:00:00")),
            mutate(lambda d: d["repos"][0].update(dirty=True)),  # ahead 状态不允许 dirty
            mutate(lambda d: d["repos"].append(dict(d["repos"][0]))),  # 重复 key+branch
            mutate(lambda d: d["repos"][0].update(key="x" * 300)),
        ]
        for index, case in enumerate(bad_cases):
            with self.subTest(index=index):
                with self.assertRaises(ds.SnapshotFormatError):
                    ds.DeviceSnapshot.from_dict(case)

        # 未知字段忽略且不回写
        with_extra = mutate(lambda d: d.update(future_field="ignored"))
        parsed = ds.DeviceSnapshot.from_dict(with_extra)
        self.assertNotIn("future_field", parsed.to_dict())
        # 字段语义一致：synced 不得 ahead
        bad_synced = ds.DeviceSnapshot.from_dict(mutate(
            lambda d: d["repos"][0].update(status="synced", ahead=0))).to_dict()
        bad_synced["repos"][0].update(status="synced", ahead=1)
        with self.assertRaises(ds.SnapshotFormatError):
            ds.DeviceSnapshot.from_dict(bad_synced)
        empty = ds.DeviceSnapshot.from_dict({"version": 1, "device": {"id": "abc", "name": "x"},
                                             "generated_at": ds.utc_now_iso(self.t0), "repos": []})
        self.assertEqual(empty.repos, ())

    def test_snapshot_minimization_and_no_sensitive_fields(self):
        pair = self.make_pair()
        repo = pair["repo_a"]
        (repo / "secret_file_name.txt").write_text("SECRET_TOKEN\nPRIVATE KEY-----\n", encoding="utf-8")
        states = ds.measure_workspace(pair["ws_a"], identity_for=lambda p: "", now=self.t0).repos
        self.assertEqual(states[0].status, ds.STATUS_DIRTY)
        result = ds.report_snapshot(
            pair["settings_a"], states, workdir=pair["store_a"],
            protected_remotes=[pair["biz"]], protected_paths=[pair["ws_a"]], now=self.t0)
        self.assertTrue(result.ok, result.message)
        raw = snapshot_blob(pair["snap"], "devices/devicea0000000001.json")
        payload = json.loads(raw)
        self.assertEqual(set(payload.keys()), {"version", "device", "generated_at", "repos"})
        self.assertEqual(set(payload["device"].keys()), {"id", "name"})
        self.assertEqual(set(payload["repos"][0].keys()), {
            "key", "branch", "status", "dirty", "dirty_count", "ahead", "behind",
            "diverged", "conflict", "verified_at", "summary"})
        self.assertEqual(payload["version"], 1)
        self.assertEqual(payload["device"]["id"], "devicea0000000001")
        self.assertRegex(payload["generated_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertTrue(payload["repos"][0]["key"].startswith("remote-sha256:"))
        self.assertEqual(payload["repos"][0]["dirty_count"], 1)
        forbidden = [
            "secret_file_name.txt", "SECRET_TOKEN", "PRIVATE KEY", "id_ed25519",
            "test@example.invalid", str(self.base), str(pair["ws_a"]), str(pair["biz"]),
            "path-sha256", "ssh", "token", "password",
        ]
        for item in forbidden:
            self.assertNotIn(item, raw)
        # 远端 blob 与工作区文件内容也不进入快照
        self.assertNotIn("secret_file_name.txt", cli(pair["snap"], "log", "-p", "main"))

        # 提交身份与说明固定、非个人
        meta = cli(pair["snap"], "log", "-1", "--format=%an%n%ae%n%s").splitlines()
        self.assertEqual(meta, ["RepoRelay", "reporelay@localhost", "设备快照更新 devicea0000000001"])

        # 即使本机 reason/summary 含敏感内容，也不得序列化
        tainted = ds.RepoState(
            repo_key="github:alice/demo", branch="main", status=ds.STATUS_DIRTY,
            dirty=True, dirty_count=1, verified_at=ds.utc_now_iso(self.t0),
            summary="SECRET_TOKEN /home/user/private/secret_file_name.txt",
            reason="SECRET_TOKEN /home/user/.ssh/id_ed25519 private_key.pem")
        tainted_snapshot = ds.DeviceSnapshot.from_states(
            [tainted], device_id="tainted0000000001", device_name="脱敏设备", now=self.t0)
        tainted_json = tainted_snapshot.to_json()
        for item in ("SECRET_TOKEN", "/home/user", "secret_file_name.txt", "id_ed25519", "private_key.pem"):
            self.assertNotIn(item, tainted_json)
        self.assertIn("本机未提交 1 项", tainted_json)
        self.assertTrue(tainted_snapshot.repos[0].is_risk)

    # ---------- 存储并发、重试、冲突 ----------

    def test_storage_preserves_other_devices_and_files(self):
        pair = self.make_pair()
        # 预置非快照文件
        write_seed_remote(pair["snap"], {"README.txt": "keep me\n"})
        states_a = ds.measure_workspace(pair["ws_a"], now=self.t0).repos
        states_b = ds.measure_workspace(pair["ws_b"], now=self.t0).repos
        res_a = ds.report_snapshot(
            pair["settings_a"], states_a, workdir=pair["store_a"],
            protected_remotes=[pair["biz"]], protected_paths=[pair["ws_a"]], now=self.t0)
        res_b = ds.report_snapshot(
            pair["settings_b"], states_b, workdir=pair["store_b"],
            protected_remotes=[pair["biz"]], protected_paths=[pair["ws_b"]], now=self.t0)
        self.assertTrue(res_a.ok, res_a.message)
        self.assertTrue(res_b.ok, res_b.message)
        tree = set(cli(pair["snap"], "ls-tree", "-r", "--name-only", "main").splitlines())
        self.assertEqual(tree, {
            "README.txt", "devices/devicea0000000001.json", "devices/deviceb0000000002.json"})

        # 幂等：相同快照再次上报不产生新提交
        head_before = cli(pair["snap"], "rev-parse", "main")
        again = ds.report_snapshot(
            pair["settings_a"], states_a, workdir=pair["store_a"],
            protected_remotes=[pair["biz"]], protected_paths=[pair["ws_a"]], now=self.t0)
        self.assertTrue(again.ok)
        self.assertIn("未变化", again.message)
        self.assertEqual(cli(pair["snap"], "rev-parse", "main"), head_before)

        # 同一 workdir 并发发布不同设备文件：串行化不损坏
        settings_c = ds.DeviceSettings(
            enabled=True, remote=str(pair["snap"]), branch="main", directory="devices",
            device_id="devicec0000000003", device_name="设备C")
        states_c = ds.measure_workspace(
            pair["ws_a"], now=self.t0 + timedelta(seconds=5)).repos
        shared = self.base / "store-shared"
        barrier = threading.Barrier(2)

        def run_publish(settings, states):
            store = ds.SnapshotStore(settings, shared)
            barrier.wait(timeout=10)
            return store.publish(
                ds.DeviceSnapshot.from_states(
                    states, device_id=settings.device_id, device_name=settings.device_name,
                    now=self.t0))

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(run_publish, pair["settings_a"], states_a),
                pool.submit(run_publish, settings_c, states_c),
            ]
            results = [f.result(timeout=60) for f in futures]
        self.assertTrue(all(r.ok for r in results), [r.message for r in results])
        tree = set(cli(pair["snap"], "ls-tree", "-r", "--name-only", "main").splitlines())
        self.assertIn("devices/devicea0000000001.json", tree)
        self.assertIn("devices/devicec0000000003.json", tree)

    def test_push_rejection_retries_and_same_device_conflict(self):
        pair = self.make_pair()
        write_seed_remote(pair["snap"], {"README.txt": "seed\n"})
        states_a = ds.measure_workspace(pair["ws_a"], now=self.t0).repos
        store_dir = self.base / "store-retry"
        store_dir.mkdir()  # 空目录也允许作为缓存裸仓初始化
        other_clone = self.base / "other-device-clone"
        clone_of(pair["snap"], other_clone, source=pair["snap"])
        other_state = ds.measure_workspace(pair["ws_b"], now=self.t0).repos
        other_json = ds.DeviceSnapshot.from_states(
            other_state, device_id="deviceb0000000002", device_name="设备B", now=self.t0).to_json()

        real_run = relay.run
        calls = {"pushed": 0}

        def wrapper(path, *args, **kwargs):
            if (args and args[0] == "push" and Path(path) == store_dir
                    and calls["pushed"] == 0):
                calls["pushed"] += 1
                # 在本次 push 前由另一设备写入自己的文件，导致 first push 被拒
                (other_clone / "devices").mkdir(exist_ok=True)
                (other_clone / "devices" / "deviceb0000000002.json").write_text(
                    other_json, encoding="utf-8")
                cli(other_clone, "add", "devices")
                cli(other_clone, "commit", "-m", "other device")
                cli(other_clone, "push", "origin", "main")
            return real_run(path, *args, **kwargs)

        with patch.object(ds.relay, "run", side_effect=wrapper):
            result = ds.report_snapshot(
                pair["settings_a"], states_a, workdir=store_dir,
                protected_remotes=[pair["biz"]], protected_paths=[pair["ws_a"]])
        self.assertTrue(result.ok, result.message)
        self.assertGreaterEqual(calls["pushed"], 1)
        tree = set(cli(pair["snap"], "ls-tree", "-r", "--name-only", "main").splitlines())
        self.assertEqual(tree, {
            "README.txt", "devices/devicea0000000001.json", "devices/deviceb0000000002.json"})

        # 同一设备 ID 在 push 期间被另一台机器更新：检测冲突且不覆盖
        clash_remote = bare_remote(self.base, "clash")
        write_seed_remote(clash_remote, {"README.txt": "seed\n"})
        clash_settings = ds.DeviceSettings(
            enabled=True, remote=str(clash_remote), branch="main", directory="devices",
            device_id="devicea0000000001", device_name="设备A")
        clash_store = self.base / "store-clash"
        clash_store.mkdir()
        clash_clone = self.base / "clash-clone"
        clone_of(clash_remote, clash_clone)
        external_snapshot = ds.DeviceSnapshot.from_states(
            [ds.RepoState(repo_key="github:other/machine", branch="main",
                          status=ds.STATUS_SYNCED, verified_at=ds.utc_now_iso(self.t0))],
            device_id="devicea0000000001", device_name="另一台同名设备",
            now=self.t0 + timedelta(seconds=1))
        external_json = external_snapshot.to_json()
        clash_calls = {"pushed": 0}

        def clash_wrapper(path, *args, **kwargs):
            if (args and args[0] == "push" and Path(path) == clash_store
                    and clash_calls["pushed"] == 0):
                clash_calls["pushed"] += 1
                (clash_clone / "devices").mkdir(exist_ok=True)
                (clash_clone / "devices" / "devicea0000000001.json").write_text(
                    external_json, encoding="utf-8")
                cli(clash_clone, "add", "devices")
                cli(clash_clone, "commit", "-m", "same id other machine")
                cli(clash_clone, "push", "origin", "main")
            return real_run(path, *args, **kwargs)

        with patch.object(ds.relay, "run", side_effect=clash_wrapper):
            clash_result = ds.report_snapshot(
                clash_settings, states_a, workdir=clash_store,
                protected_remotes=[pair["biz"]], protected_paths=[pair["ws_a"]])
        self.assertFalse(clash_result.ok)
        self.assertEqual(clash_result.state, "conflict")
        self.assertIn("冲突", clash_result.message)
        self.assertIn("未覆盖", clash_result.message)
        remote_json = snapshot_blob(clash_remote, "devices/devicea0000000001.json")
        self.assertEqual(remote_json, external_json)

    # ---------- 总览过滤 ----------

    def test_build_overview_and_filter_rows(self):
        settings = ds.DeviceSettings(
            enabled=True, device_id="localdevice00001", device_name="本机",
            expiry_seconds=3600)
        states = [
            ds.RepoState(repo_key="github:a/dirty", branch="main", status=ds.STATUS_DIRTY,
                         dirty=True, dirty_count=1, verified_at=ds.utc_now_iso(self.t0),
                         repo_path=self.base / "dirty"),
            ds.RepoState(repo_key="github:a/ahead", branch="main", status=ds.STATUS_AHEAD,
                         ahead=2, verified_at=ds.utc_now_iso(self.t0),
                         repo_path=self.base / "ahead"),
            ds.RepoState(repo_key="github:a/synced", branch="main", status=ds.STATUS_SYNCED,
                         verified_at=ds.utc_now_iso(self.t0),
                         repo_path=self.base / "synced"),
        ]
        reported_snapshot = ds.DeviceSnapshot.from_states(
            [ds.RepoState(repo_key="github:a/behind", branch="dev", status=ds.STATUS_BEHIND,
                          behind=3, verified_at=ds.utc_now_iso(self.t0))],
            device_id="otherdevice00001", device_name="另一台", now=self.t0)
        overview = ds.build_overview(
            settings, states,
            pull_result=ds.PullResult(True, ds.DEVICE_OK, snapshots=(reported_snapshot,)),
            now=self.t0)
        self.assertEqual(overview.state, ds.DEVICE_OK)
        self.assertEqual(len(overview.rows), 4)
        self.assertEqual(overview.risk_count, 3)

        risk = ds.filter_rows(overview.rows, status="risk")
        self.assertEqual({r.repo_key for r in risk},
                         {"github:a/dirty", "github:a/ahead", "github:a/behind"})
        synced = ds.filter_rows(overview.rows, status=ds.STATUS_SYNCED)
        self.assertEqual([r.repo_key for r in synced], ["github:a/synced"])
        other = ds.filter_rows(overview.rows, device="otherdevice00001")
        self.assertEqual([r.repo_key for r in other], ["github:a/behind"])
        by_branch = ds.filter_rows(overview.rows, query="dev")
        self.assertEqual([r.repo_key for r in by_branch], ["github:a/behind"])
        by_reason = ds.filter_rows(overview.rows, query="本机有 1 项未提交")
        self.assertEqual([r.repo_key for r in by_reason], ["github:a/dirty"])
        self.assertEqual(ds.filter_rows(overview.rows, query="不存在"), [])
        self.assertEqual(ds.filter_rows(overview.rows, risk_only=True, status="any"), risk)

    def test_measure_workspace_exclude_filters_before_identity_and_measure(self):
        pair = self.make_pair()
        ignored = pair["repo_a"]
        normal = pair["ws_a"] / "项目二"
        clone_of(pair["biz"], normal)
        events = []

        def identity_for(path):
            p = Path(path).resolve()
            events.append(("identity", p))
            return ""

        def exclude(path):
            p = Path(path).resolve()
            events.append(("exclude", p))
            return p == ignored.resolve()

        with patch.object(relay, "fetch", wraps=relay.fetch) as fetch, \
                patch.object(ds, "measure_repo", wraps=ds.measure_repo) as measure:
            measurement = ds.measure_workspace(
                pair["ws_a"], identity_for=identity_for, now=self.t0, exclude=exclude)
        self.assertEqual(measurement.errors, ())
        self.assertEqual([r.repo_path.resolve() for r in measurement.repos], [normal.resolve()])
        self.assertEqual([p for kind, p in events if kind == "identity"], [normal.resolve()])
        self.assertIn(("exclude", ignored.resolve()), events)
        self.assertLess(events.index(("exclude", normal.resolve())),
                        events.index(("identity", normal.resolve())))
        self.assertEqual(measure.call_count, 1)
        self.assertEqual(Path(measure.call_args.args[0]).resolve(), normal.resolve())
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(Path(fetch.call_args.args[0].path).resolve(), normal.resolve())

        with patch.object(relay, "fetch", wraps=relay.fetch):
            all_states = ds.measure_workspace(pair["ws_a"], now=self.t0).repos
        self.assertEqual({s.repo_path.resolve() for s in all_states},
                         {ignored.resolve(), normal.resolve()})
        with patch.object(relay, "scan", side_effect=relay.Stop("模拟扫描错误")):
            failed = ds.measure_workspace(pair["ws_a"], fetch=False, exclude=exclude)
        self.assertEqual(failed.repos, ())
        self.assertEqual(failed.errors, ("模拟扫描错误",))

    # ---------- 同仓库同分支多副本聚合与过期上报保护 ----------

    def test_duplicate_repo_branch_consistent_clones_aggregate_snapshot(self):
        pair = self.make_pair()
        dup = pair["ws_a"] / "项目一副本"
        clone_of(pair["biz"], dup)
        states = ds.measure_workspace(
            pair["ws_a"], identity_for=lambda p: "", now=self.t0).repos
        self.assertEqual(len(states), 2)
        self.assertEqual(len({s.repo_key for s in states}), 1)
        self.assertEqual({s.status for s in states}, {ds.STATUS_SYNCED})
        self.assertEqual({s.repo_path for s in states}, {pair["repo_a"], dup})
        merged_key = states[0].repo_key
        other = ds.RepoState(
            repo_key="github:alice/other", branch="main", status=ds.STATUS_SYNCED,
            verified_at=ds.utc_now_iso(self.t0))
        snapshot = ds.DeviceSnapshot.from_states(
            (*states, other), device_id=pair["settings_a"].device_id,
            device_name=pair["settings_a"].device_name, now=self.t0)
        self.assertEqual([s.repo_key for s in snapshot.repos],
                         [merged_key, "github:alice/other"])
        merged = snapshot.repos[0]
        self.assertEqual(merged.status, ds.STATUS_SYNCED)
        self.assertEqual(merged.summary, "与远端一致，本地干净")
        self.assertFalse(merged.dirty)
        self.assertEqual(ds.DeviceSnapshot.from_dict(snapshot.to_dict()).repos[0], merged)

        # 混合偏移时间按 UTC 解析取最早
        offset_states = [
            ds.RepoState(repo_key="github:alice/shared", branch="main",
                         status=ds.STATUS_UNKNOWN, verified_at="2026-12-27T10:00:00+08:00"),
            ds.RepoState(repo_key="github:alice/shared", branch="main",
                         status=ds.STATUS_UNKNOWN, verified_at="2026-12-27T03:00:00Z"),
        ]
        mixed = ds.DeviceSnapshot.from_states(
            offset_states, device_id="mixdevice00000001", device_name="混合时间", now=self.t0)
        self.assertEqual(len(mixed.repos), 1)
        self.assertEqual(mixed.repos[0].verified_at, "2026-12-27T10:00:00+08:00")
        self.assertEqual(mixed.repos[0].summary, "状态未知")

        # 一致多副本 summary 由状态重建，不受首个 state.summary 影响
        unknown_states = [
            ds.RepoState(repo_key="github:alice/unknown", branch="main",
                         status=ds.STATUS_UNKNOWN, verified_at=ds.utc_now_iso(self.t0),
                         summary=ds.MULTI_COPY_SUMMARY),
            ds.RepoState(repo_key="github:alice/unknown", branch="main",
                         status=ds.STATUS_UNKNOWN, verified_at=ds.utc_now_iso(self.t0),
                         summary="任意文本"),
        ]
        canonical = ds.DeviceSnapshot.from_states(
            unknown_states, device_id="canon00000000001", device_name="规范摘要", now=self.t0)
        self.assertEqual(canonical.repos[0].summary, "状态未知")

        # 不同 branch 不聚合
        branches = ds.DeviceSnapshot.from_states(
            [ds.RepoState(repo_key=merged_key, branch="main", status=ds.STATUS_SYNCED,
                          verified_at=ds.utc_now_iso(self.t0)),
             ds.RepoState(repo_key=merged_key, branch="dev", status=ds.STATUS_SYNCED,
                          verified_at=ds.utc_now_iso(self.t0))],
            device_id="branch0000000001", device_name="分支", now=self.t0)
        self.assertEqual(len(branches.repos), 2)

        duplicate_payload = snapshot.to_dict()
        duplicate_payload["repos"].append(dict(duplicate_payload["repos"][0]))
        with self.assertRaises(ds.SnapshotFormatError):
            ds.DeviceSnapshot.from_dict(duplicate_payload)

        published = ds.report_snapshot(
            pair["settings_a"], (*states, other), workdir=pair["store_a"],
            protected_remotes=[pair["biz"]], protected_paths=[pair["ws_a"], pair["ws_b"]],
            now=self.t0)
        self.assertTrue(published.ok, published.message)
        self.assertEqual(published.state, ds.DEVICE_OK)
        raw = snapshot_blob(pair["snap"], f"devices/{pair['settings_a'].device_id}.json")
        self.assertEqual(len(json.loads(raw)["repos"]), 2)
        for forbidden in (str(pair["ws_a"]), str(pair["repo_a"]), str(dup),
                          "项目一副本", "base.txt"):
            self.assertNotIn(forbidden, raw)
        local_overview = ds.build_overview(
            pair["settings_a"], states,
            pull_result=ds.PullResult(True, ds.DEVICE_EMPTY), now=self.t0)
        local_rows = [r for r in local_overview.rows if r.is_local]
        self.assertEqual(len(local_rows), 2)
        self.assertEqual({r.repo_path for r in local_rows}, {pair["repo_a"], dup})
        self.assertTrue(all(r.status == ds.STATUS_SYNCED for r in local_rows))
        overview = ds.collect_overview(
            pair["settings_b"], [], workdir=pair["store_b"],
            protected_remotes=[pair["biz"]], protected_paths=[pair["ws_b"]],
            now=self.t0 + timedelta(seconds=60))
        self.assertEqual(overview.state, ds.DEVICE_OK)
        reported = [r for r in overview.rows
                    if r.source == ds.SOURCE_REPORTED and r.repo_key == merged_key]
        self.assertEqual(len(reported), 1)
        self.assertEqual(reported[0].status, ds.STATUS_SYNCED)
        self.assertIsNone(reported[0].repo_path)
        other_row = [r for r in overview.rows
                     if r.repo_key == "github:alice/other" and r.source == ds.SOURCE_REPORTED]
        self.assertEqual(len(other_row), 1)
        self.assertEqual(other_row[0].status, ds.STATUS_SYNCED)

    def test_duplicate_repo_branch_inconsistent_clones_aggregate_unknown(self):
        pair = self.make_pair()
        dup = pair["ws_a"] / "项目一副本"
        clone_of(pair["biz"], dup)
        (pair["repo_a"] / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        states = ds.measure_workspace(
            pair["ws_a"], identity_for=lambda p: "", now=self.t0).repos
        self.assertEqual(len(states), 2)
        self.assertEqual({s.status for s in states}, {ds.STATUS_DIRTY, ds.STATUS_SYNCED})
        merged_key = states[0].repo_key
        other = ds.RepoState(
            repo_key="github:alice/other", branch="main", status=ds.STATUS_SYNCED,
            verified_at=ds.utc_now_iso(self.t0))
        snapshot = ds.DeviceSnapshot.from_states(
            (*states, other), device_id=pair["settings_a"].device_id,
            device_name=pair["settings_a"].device_name, now=self.t0)
        merged = [s for s in snapshot.repos if s.repo_key == merged_key][0]
        self.assertEqual(merged.status, ds.STATUS_UNKNOWN)
        self.assertFalse(merged.dirty or merged.dirty_count or merged.ahead
                         or merged.behind or merged.diverged or merged.conflict)
        self.assertEqual(merged.summary, ds.MULTI_COPY_SUMMARY)
        self.assertIn("多个本地副本", merged.summary)
        self.assertIn("不一致", merged.summary)
        self.assertEqual(snapshot.repos[-1].repo_key, "github:alice/other")
        self.assertEqual(snapshot.repos[-1].status, ds.STATUS_SYNCED)

        payload = snapshot.to_dict()
        merged_payload = [r for r in payload["repos"] if r["key"] == merged_key][0]
        merged_payload["summary"] = "SECRET /home/private/path"
        parsed = ds.DeviceSnapshot.from_dict(payload)
        self.assertEqual(
            [r for r in parsed.repos if r.repo_key == merged_key][0].summary, "状态未知")
        payload2 = snapshot.to_dict()
        merged_payload2 = [r for r in payload2["repos"] if r["key"] == merged_key][0]
        merged_payload2["dirty"] = True
        merged_payload2["dirty_count"] = 1
        parsed2 = ds.DeviceSnapshot.from_dict(payload2)
        self.assertEqual(
            [r for r in parsed2.repos if r.repo_key == merged_key][0].summary, "状态未知")
        parsed_valid = ds.DeviceSnapshot.from_dict(snapshot.to_dict())
        self.assertEqual(
            [r for r in parsed_valid.repos if r.repo_key == merged_key][0].summary,
            ds.MULTI_COPY_SUMMARY)

        published = ds.report_snapshot(
            pair["settings_a"], (*states, other), workdir=pair["store_a"],
            protected_remotes=[pair["biz"]], protected_paths=[pair["ws_a"], pair["ws_b"]],
            now=self.t0)
        self.assertTrue(published.ok, published.message)
        raw = snapshot_blob(pair["snap"], f"devices/{pair['settings_a'].device_id}.json")
        for forbidden in (str(pair["ws_a"]), "dirty.txt", "项目一副本", "SECRET"):
            self.assertNotIn(forbidden, raw)
        local_overview = ds.build_overview(
            pair["settings_a"], states,
            pull_result=ds.PullResult(True, ds.DEVICE_EMPTY), now=self.t0)
        local_rows = [r for r in local_overview.rows if r.is_local]
        self.assertEqual(len(local_rows), 2)
        self.assertEqual({r.status for r in local_rows}, {ds.STATUS_DIRTY, ds.STATUS_SYNCED})
        overview = ds.collect_overview(
            pair["settings_b"], [], workdir=pair["store_b"],
            protected_remotes=[pair["biz"]], protected_paths=[pair["ws_b"]],
            now=self.t0 + timedelta(seconds=60))
        reported = [r for r in overview.rows
                    if r.source == ds.SOURCE_REPORTED and r.repo_key == merged_key]
        self.assertEqual(len(reported), 1)
        self.assertEqual(reported[0].status, ds.STATUS_UNKNOWN)
        self.assertIn(ds.MULTI_COPY_SUMMARY, reported[0].reason)
        self.assertNotIn("已同步", reported[0].status_label)
        other_row = [r for r in overview.rows
                     if r.repo_key == "github:alice/other" and r.source == ds.SOURCE_REPORTED]
        self.assertEqual(other_row[0].status, ds.STATUS_SYNCED)

    def test_report_snapshot_and_publish_skip_when_not_current(self):
        pair = self.make_pair()
        states = ds.measure_workspace(pair["ws_a"], now=self.t0).repos
        result = ds.report_snapshot(
            pair["settings_a"], states, workdir=pair["store_a"],
            protected_remotes=[pair["biz"]], protected_paths=[pair["ws_a"]],
            now=self.t0, is_current=lambda: False)
        self.assertFalse(result.ok)
        self.assertEqual(result.state, ds.PUBLISH_STALE)
        self.assertIn("已过期或已取消", result.message)
        self.assertFalse(pair["store_a"].exists())
        self.assertEqual(cli(pair["snap"], "for-each-ref"), "")

        checks = []

        def toggling():
            checks.append(1)
            return len(checks) == 1

        with patch.object(ds.relay, "run", side_effect=AssertionError("过期代不应访问 Git")):
            result2 = ds.report_snapshot(
                pair["settings_a"], states, workdir=pair["store_a"],
                protected_remotes=[pair["biz"]], protected_paths=[pair["ws_a"]],
                now=self.t0, is_current=toggling)
        self.assertFalse(result2.ok)
        self.assertEqual(result2.state, ds.PUBLISH_STALE)
        self.assertGreaterEqual(len(checks), 2)
        self.assertFalse(pair["store_a"].exists())

        snapshot = ds.DeviceSnapshot.from_states(
            states, device_id=pair["settings_a"].device_id,
            device_name=pair["settings_a"].device_name, now=self.t0)
        for trigger in ("fetch", "commit-tree"):
            store_dir = self.base / f"store-cancel-{trigger}"
            store = ds.SnapshotStore(
                pair["settings_a"], store_dir, protected_remotes=[pair["biz"]],
                protected_paths=[pair["ws_a"]])
            canceled = {"flag": False}
            orig_run = ds.relay.run
            pushes = []

            def wrapper(path, *args, **kwargs):
                if args and args[0] == "push":
                    pushes.append(args)
                if args and args[0] == trigger:
                    canceled["flag"] = True
                return orig_run(path, *args, **kwargs)

            with patch.object(ds.relay, "run", side_effect=wrapper):
                published = store.publish(
                    snapshot, is_current=lambda: not canceled["flag"])
            self.assertFalse(published.ok, trigger)
            self.assertEqual(published.state, ds.PUBLISH_STALE, trigger)
            self.assertEqual(pushes, [], trigger)
            self.assertEqual(cli(pair["snap"], "for-each-ref"), "", trigger)

    def test_measure_repo_rechecks_state_after_fetch(self):
        pair = self.make_pair()
        orig_fetch = relay.fetch

        def run_scenario(name, mutate, *, prepare=None):
            repo = pair["ws_a"] / name
            clone_of(pair["biz"], repo)
            gate = threading.Event()
            entered = threading.Event()

            def blocking_fetch(repo_obj, key, **kwargs):
                if prepare is not None:
                    prepare()
                upstream = orig_fetch(repo_obj, key, **kwargs)
                entered.set()
                gate.wait(10)
                return upstream

            result = {}
            with patch.object(relay, "fetch", side_effect=blocking_fetch):
                worker = threading.Thread(
                    target=lambda: result.setdefault(
                        "state", ds.measure_repo(repo, now=self.t0)))
                worker.start()
                self.assertTrue(entered.wait(5), name)
                try:
                    mutate(repo)
                finally:
                    gate.set()
                worker.join(10)
            self.assertFalse(worker.is_alive(), name)
            return repo, result["state"]

        _, unchanged = run_scenario("前无变化", lambda repo: None)
        self.assertEqual((unchanged.status, unchanged.dirty), (ds.STATUS_SYNCED, False))

        _, edited = run_scenario(
            "编辑已跟踪",
            lambda repo: (repo / "base.txt").write_text("edited\n", encoding="utf-8"))
        self.assertEqual((edited.status, edited.dirty, edited.dirty_count),
                         (ds.STATUS_DIRTY, True, 1))
        self.assertIn("本机未提交 1 项", edited.summary)

        _, committed = run_scenario(
            "本地提交", lambda repo: commit_file(repo, "local.txt", "local\n"))
        self.assertEqual((committed.status, committed.ahead, committed.behind, committed.dirty),
                         (ds.STATUS_AHEAD, 1, 0, False))
        self.assertIn("待推送 1 个提交", committed.summary)

        _, branched = run_scenario(
            "切换分支", lambda repo: cli(repo, "switch", "-c", "other-branch"))
        self.assertEqual(branched.status, ds.STATUS_UNKNOWN)
        self.assertEqual(branched.branch, "other-branch")
        self.assertEqual((branched.ahead, branched.behind), (0, 0))
        self.assertIn("分支或远端配置发生变化", branched.reason)
        self.assertEqual(branched.repo_key, ds.repo_key(str(pair["biz"])))

        other_remote = bare_remote(self.base, "other-remote")
        _, remote_changed = run_scenario(
            "改远端", lambda repo: cli(repo, "remote", "set-url", "origin", str(other_remote)))
        self.assertEqual(remote_changed.status, ds.STATUS_UNKNOWN)
        self.assertEqual(remote_changed.repo_key, ds.repo_key(str(other_remote)))
        self.assertIn("分支或远端配置发生变化", remote_changed.reason)
        self.assertNotIn(str(other_remote), remote_changed.reason)

        def make_conflict(repo):
            cli(repo, "switch", "-c", "other")
            (repo / "base.txt").write_text("other\n", encoding="utf-8")
            cli(repo, "add", "base.txt")
            cli(repo, "commit", "-m", "other")
            cli(repo, "switch", "main")
            (repo / "base.txt").write_text("main\n", encoding="utf-8")
            cli(repo, "add", "base.txt")
            cli(repo, "commit", "-m", "main")
            subprocess.run(["git", "-C", str(repo), "merge", "other"],
                           capture_output=True, text=True, check=False)

        _, conflicted = run_scenario("改为冲突", make_conflict)
        self.assertEqual((conflicted.status, conflicted.conflict),
                         (ds.STATUS_CONFLICT, True))
        self.assertIn("冲突", conflicted.summary)

        def make_merge_pending(repo):
            cli(repo, "switch", "-c", "other")
            commit_file(repo, "other.txt", "other\n")
            cli(repo, "switch", "main")
            subprocess.run(["git", "-C", str(repo), "merge", "--no-commit", "--no-ff", "other"],
                           capture_output=True, text=True, check=False)

        _, pending = run_scenario("改为合并待提交", make_merge_pending)
        self.assertEqual(pending.status, ds.STATUS_UNKNOWN)
        self.assertEqual(pending.summary, "合并待提交")
        self.assertIn("合并待提交", pending.reason)

        _, locked = run_scenario(
            "index.lock", lambda repo: (repo / ".git" / "index.lock").touch())
        self.assertEqual(locked.status, ds.STATUS_UNKNOWN)
        self.assertIn("index.lock", locked.reason)
        self.assertIn("状态未知", locked.reason)

        repo = pair["ws_a"] / "fetch-fail-edit"
        clone_of(pair["biz"], repo)
        gate = threading.Event()
        entered = threading.Event()

        def failing_fetch(repo_obj, key, **kwargs):
            entered.set()
            gate.wait(10)
            raise relay.Stop("模拟远端不可达")

        failure = {}
        with patch.object(relay, "fetch", side_effect=failing_fetch):
            worker = threading.Thread(
                target=lambda: failure.setdefault(
                    "state", ds.measure_repo(repo, now=self.t0)))
            worker.start()
            self.assertTrue(entered.wait(5))
            try:
                (repo / "base.txt").write_text("edited on failure\n", encoding="utf-8")
            finally:
                gate.set()
            worker.join(10)
        failed = failure["state"]
        self.assertEqual(failed.status, ds.STATUS_UNKNOWN)
        self.assertTrue(failed.dirty)
        self.assertEqual(failed.dirty_count, 1)
        self.assertIn("远端核验失败", failed.reason)

        remote_worker = self.base / "remote-worker"
        clone_of(pair["biz"], remote_worker)
        _, diverged = run_scenario(
            "分叉",
            lambda repo: commit_file(repo, "local.txt", "local\n"),
            prepare=lambda: (
                commit_file(remote_worker, "remote.txt", "remote\n"),
                cli(remote_worker, "push", "origin", "main")))
        self.assertEqual(diverged.status, ds.STATUS_DIVERGED)
        self.assertGreaterEqual(diverged.ahead, 1)
        self.assertGreaterEqual(diverged.behind, 1)

        other_biz = bare_remote(self.base, "other-biz")
        other_seed = self.base / "other-seed"
        init_repo(other_seed)
        cli(other_seed, "remote", "add", "origin", str(other_biz))
        cli(other_seed, "push", "-u", "origin", "main")
        other_repo = pair["ws_a"] / "其他仓"
        clone_of(other_biz, other_repo)
        other_state = ds.measure_repo(other_repo, now=self.t0)
        self.assertEqual(other_state.status, ds.STATUS_SYNCED)
        published = ds.report_snapshot(
            pair["settings_a"], [edited, other_state], workdir=pair["store_a"],
            protected_remotes=[pair["biz"], other_biz],
            protected_paths=[pair["ws_a"], pair["ws_b"]], now=self.t0)
        self.assertTrue(published.ok, published.message)
        raw = snapshot_blob(pair["snap"], f"devices/{pair['settings_a'].device_id}.json")
        payload = {row["key"]: row for row in json.loads(raw)["repos"]}
        self.assertEqual(payload[edited.repo_key]["status"], ds.STATUS_DIRTY)
        self.assertEqual(payload[edited.repo_key]["dirty"], True)
        self.assertEqual(payload[other_state.repo_key]["status"], ds.STATUS_SYNCED)
        overview = ds.collect_overview(
            pair["settings_b"], [], workdir=pair["store_b"],
            protected_remotes=[pair["biz"], other_biz], protected_paths=[pair["ws_b"]],
            now=self.t0 + timedelta(seconds=60))
        reported = {r.repo_key: r for r in overview.rows if r.source == ds.SOURCE_REPORTED}
        self.assertEqual(reported[edited.repo_key].status, ds.STATUS_DIRTY)
        self.assertEqual(reported[other_state.repo_key].status, ds.STATUS_SYNCED)


if __name__ == "__main__":
    unittest.main()
