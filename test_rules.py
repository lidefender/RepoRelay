"""rules.py 的单元测试：三段式解析、校验、保护、原子写入与并发变化检测。"""
import hashlib
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import rules


def init_git(path: Path, branch="main"):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", branch, str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Tester"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "t@example.com"], check=True, capture_output=True)
    (path / "README.md").write_text("# demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "init"], check=True, capture_output=True)


def git_cmd(path: Path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True).stdout.strip()


def make_source(common="通用规则 v1\n", dev="开发规则 v1\n", project="主仓专有内容\n", eol="\n", bom=False):
    text = (
        f"<!-- REPORelay:COMMON:BEGIN -->{eol}"
        f"# 通用规则{eol}{eol}{common.replace(chr(10), eol)}"
        f"<!-- REPORelay:COMMON:END -->{eol}{eol}"
        f"<!-- REPORelay:DEVELOPMENT:BEGIN -->{eol}"
        f"# 代码开发规则{eol}{eol}{dev.replace(chr(10), eol)}"
        f"<!-- REPORelay:DEVELOPMENT:END -->{eol}{eol}"
        f"<!-- REPORelay:PROJECT:BEGIN -->{eol}"
        f"# 项目专有规则{eol}{eol}{project.replace(chr(10), eol)}"
        f"<!-- REPORelay:PROJECT:END -->{eol}"
    )
    raw = text.encode("utf-8")
    return (b"\xef\xbb\xbf" + raw) if bom else raw


def sha_of(heading: str, content_lf: str) -> str:
    body = f"{heading}\n\n{content_lf}"
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def make_target(common="通用规则 v1\n", dev="开发规则 v1\n", project="子仓专有规则\n",
                *, eol="\n", bom=False, include_hashes=True, trailing_eol=True,
                prefix="", suffix="", common_sha=None, dev_sha=None):
    c_sha = common_sha if common_sha is not None else sha_of("# 通用规则", common)
    d_sha = dev_sha if dev_sha is not None else sha_of("# 代码开发规则", dev)
    c_hash = f"<!-- REPORelay:COMMON:SHA256={c_sha} -->{eol}" if include_hashes else ""
    d_hash = f"<!-- REPORelay:DEVELOPMENT:SHA256={d_sha} -->{eol}" if include_hashes else ""
    end_nl = eol if trailing_eol else ""
    text = (
        prefix
        + f"<!-- REPORelay:COMMON:BEGIN -->{eol}{c_hash}"
        + f"# 通用规则{eol}{eol}{common.replace(chr(10), eol)}"
        + f"<!-- REPORelay:COMMON:END -->{eol}{eol}"
        + f"<!-- REPORelay:DEVELOPMENT:BEGIN -->{eol}{d_hash}"
        + f"# 代码开发规则{eol}{eol}{dev.replace(chr(10), eol)}"
        + f"<!-- REPORelay:DEVELOPMENT:END -->{eol}{eol}"
        + f"<!-- REPORelay:PROJECT:BEGIN -->{eol}"
        + f"# 项目专有规则{eol}{eol}{project.replace(chr(10), eol)}"
        + f"<!-- REPORelay:PROJECT:END -->{end_nl}"
        + suffix
    )
    raw = text.encode("utf-8")
    return (b"\xef\xbb\xbf" + raw) if bom else raw


class RulesTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "code"
        self.root.mkdir()
        (self.root / "CLAUDE.md").write_bytes(make_source())

    def tearDown(self):
        self._tmp.cleanup()

    def make_child(self, rel="sub"):
        repo = self.root / rel
        init_git(repo)
        return repo

    def test_create_both_files_and_idempotent_rerun(self):
        child = self.make_child("app1")
        plan = rules.preview(self.root, [child])
        self.assertTrue(plan.repos[0].actionable)
        self.assertEqual(plan.repos[0].kind_label, "首次接入")
        self.assertEqual({f.status for f in plan.repos[0].files}, {"create"})

        report = rules.apply(plan)
        self.assertFalse(report.aborted)
        self.assertEqual(report.count("written"), 2)

        for name in ("CLAUDE.md", "AGENTS.md"):
            content = (child / name).read_text(encoding="utf-8")
            self.assertIn("通用规则 v1", content)
            self.assertIn("开发规则 v1", content)
            self.assertNotIn("主仓专有内容", content)
            self.assertIn(f"SHA256={sha_of('# 通用规则', '通用规则 v1' + chr(10))}", content)
            self.assertIn(f"SHA256={sha_of('# 代码开发规则', '开发规则 v1' + chr(10))}", content)
            self.assertIn("# 项目专有规则", content)

        # 不修改 Git 索引（两个文件仍是未跟踪）
        status = git_cmd(child, "status", "--porcelain=v1")
        self.assertIn("?? CLAUDE.md", status)
        self.assertIn("?? AGENTS.md", status)

        # 重复执行零差异、无写入、mtime 不变
        mtimes = {n: (child / n).stat().st_mtime_ns for n in ("CLAUDE.md", "AGENTS.md")}
        plan2 = rules.preview(self.root, [child])
        self.assertEqual(plan2.repos[0].status, "unchanged")
        report2 = rules.apply(plan2)
        self.assertEqual(report2.count("written"), 0)
        for n in ("CLAUDE.md", "AGENTS.md"):
            self.assertEqual((child / n).stat().st_mtime_ns, mtimes[n])

    def test_update_only_changed_section_preserves_other_and_project_bytes(self):
        child = self.make_child("svc")
        (child / "CLAUDE.md").write_bytes(
            make_target(project="CLAUDE 独有说明\n参考 AGENTS.md\n", prefix="<!-- header -->\n\n")
        )
        (child / "AGENTS.md").write_bytes(
            make_target(project="AGENTS 独有命令 python build.py\n", trailing_eol=False)
        )
        # 仅修改主仓 COMMON 段和 PROJECT 段
        (self.root / "CLAUDE.md").write_bytes(
            make_source(common="通用规则 v2\n新增条目\n", dev="开发规则 v1\n", project="主仓绝密专有\n")
        )
        plan = rules.preview(self.root, [child])
        self.assertEqual(plan.repos[0].kind_label, "日常更新")
        for fp in plan.repos[0].files:
            self.assertEqual(fp.changed_sections, ("COMMON",))

        before_c = (child / "CLAUDE.md").read_bytes()
        before_a = (child / "AGENTS.md").read_bytes()
        report = rules.apply(plan)
        self.assertEqual(report.count("written"), 2)

        after_c = (child / "CLAUDE.md").read_bytes()
        after_a = (child / "AGENTS.md").read_bytes()
        # 前缀、DEVELOPMENT、PROJECT 段及末尾换行原样保留
        self.assertTrue(after_c.startswith(b"<!-- header -->\n\n"))
        self.assertEqual(
            after_c[after_c.index(b"<!-- REPORelay:DEVELOPMENT:BEGIN -->"):],
            before_c[before_c.index(b"<!-- REPORelay:DEVELOPMENT:BEGIN -->"):],
        )
        self.assertEqual(
            after_a[after_a.index(b"<!-- REPORelay:DEVELOPMENT:BEGIN -->"):],
            before_a[before_a.index(b"<!-- REPORelay:DEVELOPMENT:BEGIN -->"):],
        )
        self.assertFalse(after_a.endswith(b"\n"))
        self.assertIn("CLAUDE 独有说明".encode("utf-8"), after_c)
        self.assertIn("AGENTS 独有命令".encode("utf-8"), after_a)
        self.assertNotIn("主仓绝密专有".encode("utf-8"), after_c)
        self.assertNotIn("主仓绝密专有".encode("utf-8"), after_a)

    def test_source_project_change_does_not_invalidate_preview(self):
        child = self.make_child("p1")
        (child / "CLAUDE.md").write_bytes(make_target(common="旧\n"))
        (child / "AGENTS.md").write_bytes(make_target(common="旧\n"))
        plan = rules.preview(self.root, [child])
        # 仅改主仓 PROJECT 段
        (self.root / "CLAUDE.md").write_bytes(make_source(project="主仓改了项目段\n"))
        report = rules.apply(plan)
        self.assertFalse(report.aborted)
        self.assertEqual(report.count("written"), 2)

        # 再改主仓 SHARED 段则应中止
        (child / "CLAUDE.md").write_bytes(make_target(common="旧\n"))
        plan2 = rules.preview(self.root, [child])
        (self.root / "CLAUDE.md").write_bytes(make_source(common="突然修改了通用段\n"))
        report2 = rules.apply(plan2)
        self.assertTrue(report2.aborted)
        self.assertIn("主规则共享段", report2.abort_reason)

    def test_bom_crlf_and_permissions_preserved(self):
        child = self.make_child("中文项目")
        raw_c = make_target(common="通用规则 v1\n", eol="\r\n", bom=True, project="专有\n")
        raw_a = make_target(common="通用规则 v1\n", eol="\n", bom=False, project="另一专有\n")
        (child / "CLAUDE.md").write_bytes(raw_c)
        (child / "AGENTS.md").write_bytes(raw_a)
        os.chmod(child / "CLAUDE.md", 0o755)

        # CRLF 目标与 LF 主文件一致，不应误报
        plan = rules.preview(self.root, [child])
        self.assertEqual(plan.repos[0].status, "unchanged")

        # 修改主文件后同步，保留 BOM、CRLF 和权限
        (self.root / "CLAUDE.md").write_bytes(make_source(common="通用规则 v2\n", eol="\n"))
        plan2 = rules.preview(self.root, [child])
        report = rules.apply(plan2)
        self.assertEqual(report.count("written"), 2)

        out_c = (child / "CLAUDE.md").read_bytes()
        self.assertTrue(out_c.startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"\r\n", out_c)
        self.assertNotIn(b"\r\n", out_c.replace(b"\r\n", b""))
        # 仅 POSIX 检查权限位
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE((child / "CLAUDE.md").lstat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE((child / "AGENTS.md").lstat().st_mode), 0o644)

    def test_daily_vs_onboard_for_draft_without_hashes(self):
        child = self.make_child("draft")
        (child / "CLAUDE.md").write_bytes(make_target(include_hashes=False, common="草稿通用\n"))
        # AGENTS.md 不存在，用来验证日常模式下整仓暂缓不单独补建

        daily_plan = rules.preview(self.root, [child], mode="daily")
        self.assertEqual(daily_plan.repos[0].status, "blocked")
        statuses = {f.name: f.status for f in daily_plan.repos[0].files}
        self.assertEqual(statuses["CLAUDE.md"], "blocked")
        self.assertEqual(statuses["AGENTS.md"], "skipped")
        self.assertFalse((child / "AGENTS.md").exists())

        onboard_plan = rules.preview(self.root, [child], mode="onboard")
        self.assertEqual(onboard_plan.repos[0].status, "ready")
        self.assertEqual(onboard_plan.repos[0].kind_label, "首次接入")
        report = rules.apply(onboard_plan)
        self.assertEqual(report.count("written"), 2)
        self.assertIn("SHA256=", (child / "CLAUDE.md").read_text(encoding="utf-8"))

        # 只缺其中一段 SHA256 时，两种模式都必须暂停
        broken = self.make_child("half_sha")
        text = make_target(include_hashes=False).decode("utf-8").replace(
            "<!-- REPORelay:COMMON:BEGIN -->\n",
            f"<!-- REPORelay:COMMON:BEGIN -->\n<!-- REPORelay:COMMON:SHA256={sha_of('# 通用规则', '通用规则 v1' + chr(10))} -->\n",
        )
        (broken / "CLAUDE.md").write_text(text, encoding="utf-8")
        for mode in ("daily", "onboard"):
            bp = rules.preview(self.root, [broken], mode=mode)
            self.assertEqual(bp.repos[0].status, "blocked")
            self.assertIn("DEVELOPMENT", bp.repos[0].reason)

    def test_legacy_and_corrupted_markers_and_local_edits(self):
        cases = {
            "legacy": b"<!-- migrated-root-rules: AGENTS.md sha256=abc -->\n# old\n",
            "bad_case": make_target().replace(b"REPORelay:", b"REPORELAY:"),
            "indented": b"  <!-- REPORelay:COMMON:BEGIN -->\n",
            "wrong_heading": make_target().replace(b"# \xe9\x80\x9a\xe7\x94\xa8\xe8\xa7\x84\xe5\x88\x99", b"# \xe9\x94\x99\xe8\xaf\xaf\xe6\xa0\x87\xe9\xa2\x98"),
            "empty_common": make_target(common="   \n"),
            "tampered_common": make_target(common="手改了\n", common_sha="0" * 64),
            "utf16": "你好".encode("utf-16"),
            "invalid_utf8": b"\xff\xfe\xfd",
            "unpartitioned": b"# My Legacy Project Rules\nKeep old text.\n",
            "duplicate_heading_outside": make_target(suffix="\n# 通用规则\n冲突\n"),
        }
        for name, content in cases.items():
            with self.subTest(case=name):
                child = self.make_child(name)
                (child / "CLAUDE.md").write_bytes(content)
                p = rules.preview(self.root, [child], mode="onboard")
                self.assertEqual(p.repos[0].status, "blocked")
                self.assertFalse((child / "AGENTS.md").exists())

        # PROJECT 仅有标题也允许
        proj_only = self.make_child("proj_only")
        (proj_only / "CLAUDE.md").write_bytes(
            make_target(project="").replace(b"# \xe9\xa1\xb9\xe7\x9b\xae\xe4\xb8\x93\xe6\x9c\x89\xe8\xa7\x84\xe5\x88\x99\n\n", b"# \xe9\xa1\xb9\xe7\x9b\xae\xe4\xb8\x93\xe6\x9c\x89\xe8\xa7\x84\xe5\x88\x99\n")
        )
        p_ok = rules.preview(self.root, [proj_only])
        self.assertEqual(p_ok.repos[0].status, "ready")

    def test_git_guards_staged_ignored_deleted_and_case_mismatch(self):
        # 已暂存
        c_staged = self.make_child("staged")
        (c_staged / "CLAUDE.md").write_bytes(make_target())
        git_cmd(c_staged, "add", "CLAUDE.md")
        p = rules.preview(self.root, [c_staged])
        self.assertEqual(p.repos[0].status, "blocked")
        self.assertIn("暂存", p.repos[0].reason)

        # 已跟踪但本地删除
        c_del = self.make_child("deleted")
        (c_del / "CLAUDE.md").write_bytes(make_target())
        git_cmd(c_del, "add", "CLAUDE.md")
        git_cmd(c_del, "commit", "-m", "add claude")
        (c_del / "CLAUDE.md").unlink()
        p = rules.preview(self.root, [c_del])
        self.assertEqual(p.repos[0].status, "blocked")
        self.assertIn("删除", p.repos[0].reason)

        # Git 忽略
        c_ign = self.make_child("ignored")
        (c_ign / ".gitignore").write_text("AGENTS.md\n", encoding="utf-8")
        git_cmd(c_ign, "add", ".gitignore")
        git_cmd(c_ign, "commit", "-m", "ignore agents")
        p = rules.preview(self.root, [c_ign])
        self.assertEqual(p.repos[0].status, "blocked")
        self.assertIn("忽略", p.repos[0].reason)

        # 大小写错名（在大小写不敏感或敏感 FS 上都应拦住）
        c_case = self.make_child("wrong_case")
        (c_case / "claude.md").write_bytes(make_target())
        p = rules.preview(self.root, [c_case])
        self.assertEqual(p.repos[0].status, "blocked")
        self.assertIn("大小写", p.repos[0].reason)

        # 符号链接
        if os.name != "nt":
            c_link = self.make_child("symlink")
            outside = Path(self._tmp.name) / "outside.md"
            outside.write_bytes(make_target())
            (c_link / "CLAUDE.md").symlink_to(outside)
            p = rules.preview(self.root, [c_link])
            self.assertEqual(p.repos[0].status, "blocked")
            self.assertIn("链接", p.repos[0].reason)

    def test_exclusions_nested_docs_and_multilevel_child(self):
        external = Path(self._tmp.name) / "external_repo"
        init_git(external)
        nested = self.make_child("tools/deep")
        (nested / "docs").mkdir()
        (nested / "docs" / "CLAUDE.md").write_text("nested doc untouched\n", encoding="utf-8")
        wt_target = Path(self._tmp.name) / "wt_code"
        init_git(self.root)
        wt_dir = self.root / "my_wt"
        git_cmd(self.root, "worktree", "add", "-b", "wt-branch", str(wt_dir))

        plan = rules.preview(self.root, [self.root, external, wt_dir, nested])
        by_name = {rp.rel_name: rp for rp in plan.repos}
        self.assertEqual(by_name["根仓库 /"].status, "excluded")
        self.assertEqual(by_name["外部 / external_repo"].status, "excluded")
        self.assertEqual(by_name["my_wt"].status, "excluded")
        self.assertEqual(by_name["tools/deep"].status, "ready")

        report = rules.apply(plan)
        self.assertEqual(report.count("written"), 2)
        self.assertEqual((nested / "docs" / "CLAUDE.md").read_text(encoding="utf-8"), "nested doc untouched\n")
        self.assertFalse((external / "CLAUDE.md").exists())
        self.assertFalse((wt_dir / "CLAUDE.md").exists())
        _ = wt_target

    def test_stale_target_and_partial_write_failure(self):
        c1 = self.make_child("stale")
        c2 = self.make_child("partial")
        plan = rules.preview(self.root, [c1, c2])

        # 预览后 c1 切换分支
        git_cmd(c1, "checkout", "-b", "other")

        # c2 第二份写入抛 OSError
        real_write = rules._atomic_write
        calls = []

        def flaky(path, data, mode_bits):
            calls.append(path)
            if path.parent.resolve() == c2.resolve() and path.name == "AGENTS.md":
                raise OSError("disk full")
            return real_write(path, data, mode_bits)

        with mock.patch.object(rules, "_atomic_write", side_effect=flaky):
            report = rules.apply(plan)

        self.assertFalse(report.aborted)
        self.assertFalse((c1 / "CLAUDE.md").exists())
        self.assertTrue((c2 / "CLAUDE.md").exists())
        self.assertFalse((c2 / "AGENTS.md").exists())

        by_key = {(r.rel_name, r.file_name): r.status for r in report.results}
        self.assertEqual(by_key[("stale", "CLAUDE.md")], "skipped")
        self.assertEqual(by_key[("stale", "AGENTS.md")], "skipped")
        self.assertEqual(by_key[("partial", "CLAUDE.md")], "written")
        self.assertEqual(by_key[("partial", "AGENTS.md")], "failed")

        # 重新预览 c2 只补未完成的 AGENTS.md
        replan = rules.preview(self.root, [c2])
        f_status = {f.name: f.status for f in replan.repos[0].files}
        self.assertEqual(f_status["CLAUDE.md"], "unchanged")
        self.assertEqual(f_status["AGENTS.md"], "create")
        rereport = rules.apply(replan)
        self.assertEqual(rereport.count("written"), 1)
        self.assertEqual(rereport.count("unchanged"), 1)

    def test_editor_source_crlf_bom_idempotent_and_validation(self):
        src_path = self.root / "CLAUDE.md"
        original = make_source(common="通用 v1\n", dev="开发 v1\n", project="主仓专有\n", eol="\r\n", bom=True)
        src_path.write_bytes(original)
        os.chmod(src_path, 0o644)

        entry = rules.load_editable_doc(self.root, self.root, "CLAUDE.md", is_source=True)
        self.assertTrue(entry.editable)
        self.assertFalse(entry.can_create_template)

        # CRLF + BOM 原样保存零字节差异
        after, diff = rules.build_edited_bytes(entry, entry.sections_lf)
        self.assertEqual(after, original)
        self.assertEqual(diff, "")

        # 仅修改 COMMON 段：保留 BOM、CRLF、DEVELOPMENT 与 PROJECT 原文
        updated = dict(entry.sections_lf)
        updated["COMMON"] = "# 通用规则\n\n通用 v2"
        saved_raw, diff2 = rules.save_edited_doc(entry, updated)
        self.assertTrue(saved_raw.startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"\r\n", saved_raw)
        self.assertNotIn(b"\n", saved_raw.replace(b"\r\n", b""))
        self.assertIn("通用 v2", diff2)
        self.assertIn("开发 v1".encode("utf-8"), saved_raw)
        self.assertIn("主仓专有".encode("utf-8"), saved_raw)

        # 外部并发修改后拒绝覆盖
        src_path.write_bytes(make_source(common="外部抢先改\n"))
        with self.assertRaises(rules.RuleError):
            rules.save_edited_doc(entry, updated)

        # 空共享段或注入标记均被拦截
        entry2 = rules.load_editable_doc(self.root, self.root, "CLAUDE.md", is_source=True)
        bad_empty = dict(entry2.sections_lf, COMMON="# 通用规则\n\n   ")
        with self.assertRaises(rules.RuleError):
            rules.build_edited_bytes(entry2, bad_empty)
        bad_inject = dict(entry2.sections_lf, COMMON="# 通用规则\n\n<!-- REPORelay:PROJECT:BEGIN -->")
        with self.assertRaises(rules.RuleError):
            rules.build_edited_bytes(entry2, bad_inject)

    def test_editor_missing_root_template_and_root_git_guard(self):
        # 缺失主文件允许模板预填充，并发被创建时拒绝覆盖
        (self.root / "CLAUDE.md").unlink()
        entry = rules.load_editable_doc(self.root, self.root, "CLAUDE.md", is_source=True)
        self.assertFalse(entry.editable)
        self.assertTrue(entry.can_create_template)

        (self.root / "CLAUDE.md").write_bytes(make_source(common="并发写入\n"))
        with self.assertRaises(rules.RuleError):
            rules.save_edited_doc(entry, entry.sections_lf)

        # 干净缺失时可按模板保存创建
        (self.root / "CLAUDE.md").unlink()
        entry2 = rules.load_editable_doc(self.root, self.root, "CLAUDE.md", is_source=True)
        raw, diff = rules.save_edited_doc(entry2, entry2.sections_lf)
        self.assertIn("COMMON:BEGIN", raw.decode("utf-8"))
        self.assertIn("+# 通用规则", diff)

        # 若根仓是 Git 仓且 CLAUDE.md 已暂存，拒绝编辑
        init_git(self.root)
        git_cmd(self.root, "add", "CLAUDE.md")
        blocked = rules.load_editable_doc(self.root, self.root, "CLAUDE.md", is_source=True)
        self.assertFalse(blocked.editable)
        self.assertIn("暂存", blocked.reason)

    def test_editor_child_project_only_and_guards(self):
        child = self.make_child("editor_child")
        init_raw = make_target(common="通用规则 v1\n", dev="开发规则 v1\n", project="旧专有\n")
        (child / "CLAUDE.md").write_bytes(init_raw)
        (child / "AGENTS.md").write_bytes(init_raw)

        entry = rules.load_editable_doc(self.root, child, "CLAUDE.md", is_source=False)
        self.assertTrue(entry.editable)
        self.assertEqual(entry.editable_sections, ("PROJECT",))

        # 即使尝试改 COMMON 也会被忽略，仅写回 PROJECT
        updated = dict(entry.sections_lf, COMMON="# 通用规则\n\n恶意篡改", PROJECT="# 项目专有规则\n\n新专有说明")
        saved, diff = rules.save_edited_doc(entry, updated)
        self.assertIn("新专有说明", diff)
        self.assertNotIn("恶意篡改", saved.decode("utf-8"))
        self.assertEqual(
            saved[:saved.index(b"<!-- REPORelay:PROJECT:BEGIN -->")],
            init_raw[:init_raw.index(b"<!-- REPORelay:PROJECT:BEGIN -->")],
        )
        # 日常同步预览仍为 unchanged
        plan = rules.preview(self.root, [child], mode="daily")
        self.assertEqual(plan.repos[0].status, "unchanged")

        # 未分区 / 旧标记 / 共享段篡改 / 已暂存均进入只读态
        bad_child = self.make_child("editor_bad")
        for fname, content in [
            ("CLAUDE.md", b"# old unpartitioned\n"),
            ("AGENTS.md", b"<!-- migrated-root-rules: AGENTS.md sha256=abc -->\n"),
        ]:
            (bad_child / fname).write_bytes(content)
            e = rules.load_editable_doc(self.root, bad_child, fname, is_source=False)
            self.assertFalse(e.editable)

        (bad_child / "CLAUDE.md").write_bytes(make_target(common="被手改\n", common_sha="0" * 64))
        e_tampered = rules.load_editable_doc(self.root, bad_child, "CLAUDE.md", is_source=False)
        self.assertFalse(e_tampered.editable)
        self.assertIn("本地修改", e_tampered.reason)

        (bad_child / "CLAUDE.md").write_bytes(make_target())
        git_cmd(bad_child, "add", "CLAUDE.md")
        e_staged = rules.load_editable_doc(self.root, bad_child, "CLAUDE.md", is_source=False)
        self.assertFalse(e_staged.editable)
        self.assertIn("暂存", e_staged.reason)


if __name__ == "__main__":
    unittest.main()
