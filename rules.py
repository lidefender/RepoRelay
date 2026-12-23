"""RepoRelay 规则同步：三段式标记解析、离线校验、差异规划与原子写入。"""
from __future__ import annotations

import difflib
import hashlib
import os
import re
import stat
import tempfile
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

import catalog
from relay import Stop, inside_worktree, linked, run

SOURCE_NAME = "CLAUDE.md"
TARGET_NAMES = ("CLAUDE.md", "AGENTS.md")
SECTIONS = ("COMMON", "DEVELOPMENT", "PROJECT")
SHARED_SECTIONS = ("COMMON", "DEVELOPMENT")
HEADINGS = {
    "COMMON": "# 通用规则",
    "DEVELOPMENT": "# 代码开发规则",
    "PROJECT": "# 项目专有规则",
}
SECTION_LABELS = {
    "COMMON": "通用规则",
    "DEVELOPMENT": "代码开发规则",
    "PROJECT": "项目专有规则",
}

EXAMPLE_TEMPLATE = """<!-- REPORelay:COMMON:BEGIN -->
# 通用规则

开始任务先读取项目记忆，检查仓库边界和已有改动。
<!-- REPORelay:COMMON:END -->

<!-- REPORelay:DEVELOPMENT:BEGIN -->
# 代码开发规则

修改源码前核对规格，完成后记录验证结果。
<!-- REPORelay:DEVELOPMENT:END -->

<!-- REPORelay:PROJECT:BEGIN -->
# 项目专有规则

此处仅记录当前项目的规则。
<!-- REPORelay:PROJECT:END -->
"""

_EXACT_BEGIN = re.compile(r"^<!-- REPORelay:(COMMON|DEVELOPMENT|PROJECT):BEGIN -->$")
_EXACT_END = re.compile(r"^<!-- REPORelay:(COMMON|DEVELOPMENT|PROJECT):END -->$")
_EXACT_SHA = re.compile(r"^<!-- REPORelay:(COMMON|DEVELOPMENT):SHA256=([0-9a-f]{64}) -->$")
_EXACT_REPO_PATHS_BEGIN = re.compile(r"^<!-- REPORelay:REPO_PATHS:BEGIN -->$")
_EXACT_REPO_PATHS_END = re.compile(r"^<!-- REPORelay:REPO_PATHS:END -->$")
_REPO_PATH_LINE = re.compile(
    r"^(?P<prefix>\s*[-*]\s+`)(?P<name>[^`\r\n]+)(?P<mid>`\s*[:：]\s*`)(?P<path>[^`\r\n]+)(?P<suffix>`.*)$"
)
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_ANY_REPORELAY = re.compile(r"reporelay\s*:", re.IGNORECASE)
_LEGACY_MIGRATED = re.compile(r"<!--\s*migrated-root-rules\s*:", re.IGNORECASE)
_FOREIGN_RULE_MARKER = re.compile(
    r"<!--\s*[^>]*\b(?:COMMON|DEVELOPMENT|PROJECT|RULES?)\b[^>]*\b(?:BEGIN|END)\b[^>]*-->",
    re.IGNORECASE,
)
_LINE_RE = re.compile(r"([^\r\n]*)(\r\n|\n|\r|$)")


class RuleError(Stop):
    """规则文件格式、边界或保护检查未通过。"""


class UnpartitionedError(RuleError):
    """规则文件尚未使用三段式标记。"""


@dataclass(frozen=True)
class Line:
    text: str
    eol: str
    start: int
    end: int  # 含行尾换行

    @property
    def text_end(self):
        return self.end - len(self.eol)


@dataclass(frozen=True)
class SectionSpan:
    name: str
    sha256: str | None
    begin_start: int
    replace_start: int  # 紧跟 BEGIN 行换行之后
    body_start: int     # 标题行起始
    end_start: int      # END 标记行起始
    end_finish: int     # END 标记行结束（含行尾换行）
    body: str           # 原文内容（从标题行起始到 END 行起始之前）
    heading: str
    body_after_heading: str

    @property
    def normalized_hash(self):
        return sha256_lf(self.body)


@dataclass(frozen=True)
class RepoPathEntry:
    name: str
    path_text: str
    line_idx: int


@dataclass(frozen=True)
class RepoPathsBlock:
    begin_line_idx: int
    end_line_idx: int
    entries: tuple[RepoPathEntry, ...]


@dataclass(frozen=True)
class ParsedDoc:
    text: str
    has_bom: bool
    eol: str
    sections: dict[str, SectionSpan]
    has_hashes: bool
    repo_paths: RepoPathsBlock | None = None


@dataclass(frozen=True)
class SourceDoc:
    path: Path
    raw: bytes
    doc: ParsedDoc
    common_hash: str
    dev_hash: str


@dataclass(frozen=True)
class FilePlan:
    name: str
    path: Path
    status: str  # create | onboard | update | unchanged | blocked | skipped
    reason: str
    before_raw: bytes | None
    after_raw: bytes | None
    diff: str
    changed_sections: tuple[str, ...] = ()
    mode_bits: int | None = None
    project_preview: str = ""

    @property
    def actionable(self):
        return self.status in ("create", "onboard", "update")


@dataclass(frozen=True)
class RepoPlan:
    repo_path: Path
    rel_name: str
    toplevel: Path | None
    branch: str
    head: str
    files: tuple[FilePlan, ...]
    status: str  # ready | unchanged | blocked | excluded
    reason: str = ""

    @property
    def actionable(self):
        return self.status == "ready" and any(f.actionable for f in self.files)

    @property
    def kind_label(self):
        statuses = {f.status for f in self.files if f.actionable}
        if not statuses:
            return {"unchanged": "无需变更", "blocked": "暂停", "excluded": "已排除"}.get(
                self.status, self.status)
        if statuses == {"update"}:
            return "日常更新"
        if "update" not in statuses:
            return "首次接入"
        return "首次接入 + 日常更新"


@dataclass(frozen=True)
class RulePlan:
    root: Path
    mode: str  # daily | onboard
    source: SourceDoc
    repos: tuple[RepoPlan, ...]
    catalog_file: Path | None = None
    catalog_raw: bytes | None = None


@dataclass(frozen=True)
class FileResult:
    repo_path: Path
    rel_name: str
    file_name: str
    status: str  # written | unchanged | skipped | failed
    detail: str


@dataclass(frozen=True)
class RuleReport:
    mode: str
    aborted: bool
    abort_reason: str
    results: tuple[FileResult, ...]

    def count(self, status):
        return sum(1 for r in self.results if r.status == status)


def normalize_lf(text):
    return text.replace("\r\n", "\n").replace("\r", "\n")


def sha256_lf(text):
    return hashlib.sha256(normalize_lf(text).encode("utf-8")).hexdigest()


def detect_eol(text):
    counts = {"\r\n": 0, "\n": 0, "\r": 0}
    for m in _LINE_RE.finditer(text):
        eol = m.group(2)
        if eol:
            counts[eol] += 1
    if counts["\r\n"] >= counts["\n"] and counts["\r\n"] >= counts["\r"] and counts["\r\n"] > 0:
        return "\r\n"
    if counts["\r"] > counts["\n"] and counts["\r"] > 0:
        return "\r"
    return "\n"


def convert_eol(text, eol):
    normalized = normalize_lf(text)
    return normalized if eol == "\n" else normalized.replace("\n", eol)


def decode_utf8(raw):
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        raise RuleError("文件编码为 UTF-32，仅支持 UTF-8（可选 BOM）")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise RuleError("文件编码为 UTF-16，仅支持 UTF-8（可选 BOM）")
    has_bom = raw.startswith(b"\xef\xbb\xbf")
    payload = raw[3:] if has_bom else raw
    try:
        return payload.decode("utf-8"), has_bom
    except UnicodeDecodeError as exc:
        raise RuleError(f"文件编码不是有效 UTF-8：{exc}") from exc


def _split_lines(text):
    lines = []
    for m in _LINE_RE.finditer(text):
        if m.start() == m.end() == len(text):
            break
        lines.append(Line(m.group(1), m.group(2), m.start(), m.end()))
    return lines


def _format_section_body(body_lf, eol):
    converted = convert_eol(body_lf, eol)
    if not converted.endswith(eol):
        converted += eol
    return converted


def _make_marker_block(name, body_lf, eol, *, include_sha):
    begin = f"<!-- REPORelay:{name}:BEGIN -->{eol}"
    body = _format_section_body(body_lf, eol)
    sha_line = ""
    if include_sha:
        sha_line = f"<!-- REPORelay:{name}:SHA256={sha256_lf(body_lf)} -->{eol}"
    end = f"<!-- REPORelay:{name}:END -->{eol}"
    return begin + sha_line + body + end


def build_new_file_bytes(source: SourceDoc, section_bodies: dict[str, str] | None = None):
    eol = source.doc.eol
    common_body = section_bodies["COMMON"] if section_bodies else source.doc.sections["COMMON"].body
    dev_body = section_bodies["DEVELOPMENT"] if section_bodies else source.doc.sections["DEVELOPMENT"].body
    common = _make_marker_block("COMMON", common_body, eol, include_sha=True)
    dev = _make_marker_block("DEVELOPMENT", dev_body, eol, include_sha=True)
    project = _make_marker_block("PROJECT", HEADINGS["PROJECT"] + "\n", eol, include_sha=False)
    return (common + eol + dev + eol + project).encode("utf-8")


def parse_document(raw: bytes, *, is_source: bool = False) -> ParsedDoc:
    text, has_bom = decode_utf8(raw)
    eol = detect_eol(text)
    lines = _split_lines(text)

    if not lines:
        raise UnpartitionedError("文件为空，尚未写入三段式规则标记")

    # 全文先扫描旧标记、大小写错误和其他规则标记
    events = []  # (idx, kind, name, sha_or_none)
    repo_paths_events = []  # (idx, kind)
    has_any_marker = False
    for idx, line in enumerate(lines):
        s = line.text
        if _LEGACY_MIGRATED.search(s):
            raise RuleError(f"第 {idx + 1} 行检测到旧版共享标记（migrated-root-rules），请先完成整理与审核")
        m_begin = _EXACT_BEGIN.match(s)
        if m_begin:
            has_any_marker = True
            events.append((idx, "begin", m_begin.group(1), None))
            continue
        m_end = _EXACT_END.match(s)
        if m_end:
            has_any_marker = True
            events.append((idx, "end", m_end.group(1), None))
            continue
        m_sha = _EXACT_SHA.match(s)
        if m_sha:
            has_any_marker = True
            events.append((idx, "sha", m_sha.group(1), m_sha.group(2)))
            continue
        if _EXACT_REPO_PATHS_BEGIN.match(s):
            has_any_marker = True
            repo_paths_events.append((idx, "begin"))
            continue
        if _EXACT_REPO_PATHS_END.match(s):
            has_any_marker = True
            repo_paths_events.append((idx, "end"))
            continue
        if _ANY_REPORELAY.search(s):
            raise RuleError(
                f"第 {idx + 1} 行存在异常或大小写不匹配的 REPORelay 标记：{s.strip()[:80]}"
            )
        if _FOREIGN_RULE_MARKER.search(s):
            raise RuleError(
                f"第 {idx + 1} 行检测到其他规则同步标记，已暂停：{s.strip()[:80]}"
            )

    if not has_any_marker:
        raise UnpartitionedError("文件尚未使用三段式标记，请先由 AI 整理并经人工确认")

    # 严格解析三对标记：按 COMMON、DEVELOPMENT、PROJECT 顺序各出现一次，不嵌套
    expected_idx = 0
    current = None
    begin_line_idx = {}
    end_line_idx = {}
    sha_map: dict[str, tuple[int, str]] = {}
    for idx, kind, name, digest in events:
        if kind == "begin":
            if current is not None:
                raise RuleError(f"第 {idx + 1} 行标记嵌套：{current} 尚未结束又遇到 {name}:BEGIN")
            if name in begin_line_idx:
                raise RuleError(f"第 {idx + 1} 行标记重复：{name}:BEGIN 出现多次")
            if expected_idx >= len(SECTIONS) or name != SECTIONS[expected_idx]:
                raise RuleError(f"第 {idx + 1} 行标记乱序或缺失：预期 {SECTIONS[expected_idx] if expected_idx < len(SECTIONS) else '结束'}，实际 {name}:BEGIN")
            current = name
            begin_line_idx[name] = idx
        elif kind == "sha":
            if current != name:
                raise RuleError(f"第 {idx + 1} 行校验注释位置异常：{name}:SHA256 必须紧跟 {name}:BEGIN")
            if idx != begin_line_idx[name] + 1:
                raise RuleError(f"第 {idx + 1} 行校验注释位置异常：{name}:SHA256 必须位于 {name}:BEGIN 下一行")
            if name in sha_map:
                raise RuleError(f"第 {idx + 1} 行校验注释重复：{name}:SHA256")
            sha_map[name] = (idx, digest)
        elif kind == "end":
            if current is None:
                raise RuleError(f"第 {idx + 1} 行存在多余结束标记：{name}:END")
            if current != name:
                raise RuleError(f"第 {idx + 1} 行标记错配：预期 {current}:END，实际 {name}:END")
            end_line_idx[name] = idx
            current = None
            expected_idx += 1

    if current is not None:
        raise RuleError(f"标记未闭合：{current}:BEGIN 缺少对应的 {current}:END")
    if expected_idx != len(SECTIONS):
        missing = "、".join(SECTIONS[expected_idx:])
        raise RuleError(f"缺少必要分区标记：{missing}")

    if is_source and sha_map:
        raise RuleError("主规则文件不应包含 SHA256 校验注释")

    has_hashes = False
    if not is_source:
        present = set(sha_map)
        if present == set(SHARED_SECTIONS):
            has_hashes = True
        elif present:
            missing_sha = "、".join(s for s in SHARED_SECTIONS if s not in present)
            raise RuleError(f"校验注释不完整，缺少 {missing_sha} 的 SHA256 注释")

    inside_line_indices = set()
    sections: dict[str, SectionSpan] = {}
    for name in SECTIONS:
        b_idx = begin_line_idx[name]
        e_idx = end_line_idx[name]
        for i in range(b_idx, e_idx + 1):
            inside_line_indices.add(i)
        content_idx = b_idx + 2 if name in sha_map else b_idx + 1
        if content_idx >= e_idx:
            raise RuleError(f"{SECTION_LABELS[name]}（{name}）分区为空，缺少标题 {HEADINGS[name]}")
        heading_line = lines[content_idx]
        if heading_line.text != HEADINGS[name]:
            raise RuleError(
                f"{SECTION_LABELS[name]}（{name}）标题不匹配：预期 {HEADINGS[name]!r}，实际 {heading_line.text!r}"
            )
        begin_line = lines[b_idx]
        end_line = lines[e_idx]
        body = text[heading_line.start:end_line.start]
        body_after_heading = text[heading_line.end:end_line.start]
        if name in SHARED_SECTIONS and not body_after_heading.strip():
            raise RuleError(f"{SECTION_LABELS[name]}（{name}）共享段正文不能为空")
        sections[name] = SectionSpan(
            name=name,
            sha256=sha_map[name][1] if name in sha_map else None,
            begin_start=begin_line.start,
            replace_start=begin_line.end,
            body_start=heading_line.start,
            end_start=end_line.start,
            end_finish=end_line.end,
            body=body,
            heading=heading_line.text,
            body_after_heading=body_after_heading,
        )

    # 区间外若出现同名一级标题，视为分区歧义
    heading_set = set(HEADINGS.values())
    for idx, line in enumerate(lines):
        if idx not in inside_line_indices and line.text.strip() in heading_set:
            raise RuleError(f"第 {idx + 1} 行在分区外重复出现规则标题 {line.text.strip()!r}，存在分区歧义")

    repo_paths_block = _parse_repo_paths_block(
        lines,
        repo_paths_events,
        common_heading_idx=begin_line_idx["COMMON"] + (2 if "COMMON" in sha_map else 1),
        common_end_idx=end_line_idx["COMMON"],
    )

    return ParsedDoc(
        text=text,
        has_bom=has_bom,
        eol=eol,
        sections=sections,
        has_hashes=has_hashes,
        repo_paths=repo_paths_block,
    )


def _parse_repo_paths_block(lines, events, *, common_heading_idx: int, common_end_idx: int) -> RepoPathsBlock | None:
    if not events:
        return None
    rp_begin = None
    rp_end = None
    for idx, kind in events:
        if kind == "begin":
            if rp_begin is not None and rp_end is None:
                raise RuleError(f"第 {idx + 1} 行 REPO_PATHS 标记嵌套")
            if rp_begin is not None:
                raise RuleError(f"第 {idx + 1} 行 REPO_PATHS 区块重复，仅允许出现一次")
            rp_begin = idx
        else:
            if rp_begin is None or rp_end is not None:
                raise RuleError(f"第 {idx + 1} 行存在多余的 REPO_PATHS:END 标记")
            rp_end = idx
    if rp_begin is None or rp_end is None:
        raise RuleError("REPO_PATHS 标记未闭合：缺少对应的 REPO_PATHS:END")
    if not (common_heading_idx < rp_begin < rp_end < common_end_idx):
        raise RuleError("REPO_PATHS 区块仅允许位于通用规则（COMMON）分区标题之后")

    entries: list[RepoPathEntry] = []
    seen_names: set[str] = set()
    for i in range(rp_begin + 1, rp_end):
        s = lines[i].text
        if not s.strip():
            continue
        m = _REPO_PATH_LINE.match(s)
        if not m:
            raise RuleError(
                f"第 {i + 1} 行 REPO_PATHS 格式无效，应为：- `仓库名`：`相对路径`（可选说明）"
            )
        name = m.group("name")
        path_text = m.group("path")
        if not name.strip() or name != name.strip() or not path_text.strip():
            raise RuleError(f"第 {i + 1} 行 REPO_PATHS 仓库名或相对路径不能为空或含首尾空白")
        key = unicodedata.normalize("NFC", name).casefold()
        if key in seen_names:
            raise RuleError(f"第 {i + 1} 行 REPO_PATHS 中仓库名重复：{name}")
        seen_names.add(key)
        entries.append(RepoPathEntry(name=name, path_text=path_text, line_idx=i))

    if not entries:
        raise RuleError("REPO_PATHS 区块不能为空")
    return RepoPathsBlock(begin_line_idx=rp_begin, end_line_idx=rp_end, entries=tuple(entries))


def _drive_key(path: Path) -> str:
    raw = str(path)
    drive = os.path.splitdrive(raw)[0]
    if not drive:
        m = _WIN_DRIVE_RE.match(raw)
        if m:
            drive = m.group(0)
    return drive.casefold()


def _rel_posix(anchor_path: Path, from_repo: Path) -> str:
    if _drive_key(anchor_path) != _drive_key(from_repo):
        raise RuleError(f"不支持跨盘符计算相对路径：{anchor_path} 与 {from_repo} 不在同一盘符")
    try:
        rel = os.path.relpath(str(anchor_path), str(from_repo))
    except ValueError as exc:
        raise RuleError(f"不支持跨盘符计算相对路径：{exc}") from exc
    return rel.replace("\\", "/")


def _resolve_anchor_paths(
    root: Path,
    source: SourceDoc,
    *,
    catalog_file: Path | None = None,
    catalog_overrides=None,
) -> tuple[Path | None, bytes | None, dict[str, Path]]:
    block = source.doc.repo_paths
    if block is None:
        return None, None, {}
    c_file = Path(catalog_file) if catalog_file is not None else root / catalog.FILENAME
    try:
        book = catalog.load(c_file)
    except (Stop, OSError) as exc:
        raise RuleError(f"无法读取地址清单 {c_file.name}：{exc}") from exc
    if book is None:
        raise RuleError(f"主规则包含 REPO_PATHS 区块，但未找到地址清单 {c_file}")

    exact_map = {e.name: e for e in book.entries}
    folded_map = {unicodedata.normalize("NFC", e.name).casefold(): e for e in book.entries}
    anchor_paths: dict[str, Path] = {}
    for item in block.entries:
        entry = exact_map.get(item.name) or folded_map.get(unicodedata.normalize("NFC", item.name).casefold())
        if entry is None:
            raise RuleError(f"REPO_PATHS 中的仓库 {item.name!r} 未在地址清单 {book.file.name} 中登记")
        target = entry.target(root, catalog_overrides)
        if target is None:
            raise RuleError(f"REPO_PATHS 中的仓库 {item.name!r} 在地址清单中缺少相对路径或本机目录配置")
        anchor_paths[item.name] = target.resolve() if (os.name == "nt" or not _WIN_DRIVE_RE.match(str(target))) else target
    return book.file, book.raw, anchor_paths


def render_section_body(
    source: SourceDoc,
    name: str,
    repo_path: Path,
    anchor_paths: dict[str, Path] | None = None,
) -> str:
    body = source.doc.sections[name].body
    if name != "COMMON" or source.doc.repo_paths is None:
        return body
    if not anchor_paths:
        raise RuleError("缺少仓库锚点路径映射，无法渲染 REPO_PATHS")

    out: list[str] = []
    in_block = False
    for line in _split_lines(body):
        if _EXACT_REPO_PATHS_BEGIN.match(line.text):
            in_block = True
            out.append(line.text + line.eol)
            continue
        if _EXACT_REPO_PATHS_END.match(line.text):
            in_block = False
            out.append(line.text + line.eol)
            continue
        if in_block and line.text.strip():
            m = _REPO_PATH_LINE.match(line.text)
            if not m:
                raise RuleError(f"REPO_PATHS 行格式异常：{line.text}")
            repo_name = m.group("name")
            if repo_name not in anchor_paths:
                raise RuleError(f"REPO_PATHS 中的仓库 {repo_name!r} 缺少目标路径")
            rel = _rel_posix(anchor_paths[repo_name], repo_path)
            out.append(f"{m.group('prefix')}{repo_name}{m.group('mid')}{rel}{m.group('suffix')}{line.eol}")
        else:
            out.append(line.text + line.eol)
    return "".join(out)


def _exact_entry_state(parent: Path, name: str):
    """检查目标文件名在磁盘上的精确大小写和非常规文件属性。"""
    if not parent.is_dir() or linked(parent):
        raise RuleError(f"目录不可用或为链接：{parent}")
    try:
        entries = os.listdir(parent)
    except OSError as exc:
        raise RuleError(f"无法读取目录：{exc}") from exc
    folded = name.casefold()
    matches = [entry for entry in entries if entry.casefold() == folded]
    if not matches:
        return "missing", parent / name
    if len(matches) > 1:
        raise RuleError(f"目录同时存在多个大小写变体：{'、'.join(sorted(matches))}")
    actual = matches[0]
    if actual != name:
        raise RuleError(f"文件名大小写不匹配：磁盘为 {actual}，预期为 {name}")
    path = parent / actual
    if linked(path):
        raise RuleError(f"{name} 是符号链接或重解析点，已跳过")
    try:
        st = path.lstat()
    except OSError as exc:
        raise RuleError(f"无法读取 {name} 状态：{exc}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise RuleError(f"{name} 不是常规文件，已跳过")
    return "exists", path


def _check_no_link_between(root: Path, target: Path):
    root_r = root.resolve()
    try:
        rel = target.relative_to(root_r)
    except ValueError:
        try:
            rel = target.relative_to(root)
        except ValueError as exc:
            raise RuleError("目标仓库不在当前工作目录内") from exc
    current = root
    if linked(current):
        raise RuleError("工作目录为链接，已拒绝")
    for part in rel.parts:
        current = current / part
        if linked(current):
            raise RuleError(f"路径包含符号链接或重解析点：{part}")


def _repo_snapshot(repo_path: Path, root: Path):
    if repo_path == root:
        raise RuleError("根仓库仅作规则来源，不作为目标")
    if not repo_path.is_relative_to(root):
        raise RuleError("外部目录项目暂不参与规则同步")
    _check_no_link_between(root, repo_path)
    if inside_worktree(repo_path):
        raise RuleError("关联工作树不参与规则同步")
    if not (repo_path / ".git").exists() or linked(repo_path / ".git"):
        raise RuleError("目录不是有效的独立仓库")
    toplevel_raw = run(repo_path, "rev-parse", "--show-toplevel")
    toplevel = Path(toplevel_raw).resolve()
    if toplevel != repo_path.resolve():
        raise RuleError("仓库根目录核验不一致")
    branch = run(repo_path, "symbolic-ref", "--short", "-q", "HEAD", optional=True) or "HEAD"
    try:
        head = run(repo_path, "rev-parse", "--verify", "-q", "HEAD", optional=True)
    except Stop:
        head = ""
    return toplevel, branch, head


def _git_file_guard(repo_path: Path, name: str):
    """检查目标文件在 Git 中的状态：拦截已暂存、冲突、已跟踪但删除、已忽略。"""
    status_raw = run(repo_path, "status", "--porcelain=v1", "-z", "--", name, optional=True)
    if status_raw:
        for entry in status_raw.split("\0"):
            if not entry:
                continue
            xy = entry[:2]
            if xy in ("DD", "AU", "UD", "UA", "DU", "AA", "UU"):
                raise RuleError(f"{name} 存在未解决的合并冲突")
            if xy[0] not in (" ", "?"):
                raise RuleError(f"{name} 存在已暂存改动，请先处理暂存区")
            if xy[1] == "D":
                raise RuleError(f"{name} 已被 Git 跟踪但在本地删除，已暂停")
    # 单独检查 gitignore，防止忽略文件被误写
    import subprocess
    env = os.environ.copy()
    env.setdefault("GIT_OPTIONAL_LOCKS", "0")
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    proc = subprocess.run(
        ["git", "-C", str(repo_path), "check-ignore", "-q", "--", name],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, creationflags=flags,
    )
    if proc.returncode == 0:
        raise RuleError(f"{name} 已被 Git 忽略，已暂停")
    if proc.returncode not in (0, 1):
        err = (proc.stderr or "").strip()
        raise RuleError(f"无法检查 {name} 的忽略状态：{err or proc.returncode}")


def load_source(root: Path) -> SourceDoc:
    root = Path(root)
    if not root.is_dir() or linked(root):
        raise RuleError("工作目录不可用或为链接")
    state, path = _exact_entry_state(root, SOURCE_NAME)
    if state == "missing":
        raise UnpartitionedError(f"未找到主规则文件 {root / SOURCE_NAME}")
    raw = path.read_bytes()
    doc = parse_document(raw, is_source=True)
    return SourceDoc(
        path=path,
        raw=raw,
        doc=doc,
        common_hash=doc.sections["COMMON"].normalized_hash,
        dev_hash=doc.sections["DEVELOPMENT"].normalized_hash,
    )


def _unified_diff(name: str, before_text: str, after_text: str) -> str:
    if before_text == after_text:
        return ""
    lines = difflib.unified_diff(
        normalize_lf(before_text).splitlines(keepends=True),
        normalize_lf(after_text).splitlines(keepends=True),
        fromfile=f"{name} (当前)",
        tofile=f"{name} (更新后)",
        n=2,
    )
    return "".join(lines)


def _splice_sections(
    doc: ParsedDoc,
    source: SourceDoc,
    sections_to_update: tuple[str, ...],
    section_bodies: dict[str, str] | None = None,
) -> bytes:
    """仅替换有差异的共享段内容和校验值，逐字节保留未变更段、PROJECT 段和区间外内容。"""
    text = doc.text
    # 按从后往前的顺序替换，避免前段偏移影响后段
    ordered = sorted(sections_to_update, key=lambda s: doc.sections[s].replace_start, reverse=True)
    for name in ordered:
        sec = doc.sections[name]
        src_body = section_bodies[name] if section_bodies else source.doc.sections[name].body
        digest = sha256_lf(src_body) if section_bodies else source.doc.sections[name].normalized_hash
        replacement = (
            f"<!-- REPORelay:{name}:SHA256={digest} -->{doc.eol}"
            + _format_section_body(src_body, doc.eol)
        )
        text = text[:sec.replace_start] + replacement + text[sec.end_start:]
    encoded = text.encode("utf-8")
    return (b"\xef\xbb\xbf" + encoded) if doc.has_bom else encoded


def _plan_file(
    repo_path: Path,
    name: str,
    source: SourceDoc,
    mode: str,
    *,
    anchor_paths: dict[str, Path] | None = None,
) -> FilePlan:
    try:
        state, path = _exact_entry_state(repo_path, name)
        _git_file_guard(repo_path, name)
        expected_bodies = {
            s: render_section_body(source, s, repo_path, anchor_paths)
            for s in SHARED_SECTIONS
        }
        expected_hashes = {s: sha256_lf(expected_bodies[s]) for s in SHARED_SECTIONS}
    except (RuleError, Stop, OSError) as exc:
        return FilePlan(name, repo_path / name, "blocked", str(exc), None, None, "")

    if state == "missing":
        after_raw = build_new_file_bytes(source, expected_bodies)
        after_text = after_raw.decode("utf-8")
        return FilePlan(
            name=name,
            path=path,
            status="create",
            reason="首次接入 · 新建三段式文件（项目专有段留空）",
            before_raw=None,
            after_raw=after_raw,
            diff=_unified_diff(name, "", after_text),
            changed_sections=SHARED_SECTIONS,
            mode_bits=None,
        )

    try:
        before_raw = path.read_bytes()
        mode_bits = stat.S_IMODE(path.lstat().st_mode)
    except OSError as exc:
        return FilePlan(name, path, "blocked", f"读取失败：{exc}", None, None, "")

    try:
        doc = parse_document(before_raw, is_source=False)
    except UnpartitionedError as exc:
        return FilePlan(name, path, "blocked", str(exc), before_raw, None, "", mode_bits=mode_bits)
    except RuleError as exc:
        return FilePlan(name, path, "blocked", str(exc), before_raw, None, "", mode_bits=mode_bits)

    project_preview = doc.sections["PROJECT"].body.strip()

    if not doc.has_hashes:
        if mode != "onboard":
            return FilePlan(
                name=name,
                path=path,
                status="blocked",
                reason="校验缺失（日常更新已暂停）；如为首次接入的三段式草稿，请切换「首次接入」模式",
                before_raw=before_raw,
                after_raw=None,
                diff="",
                mode_bits=mode_bits,
                project_preview=project_preview,
            )
        after_raw = _splice_sections(doc, source, SHARED_SECTIONS, expected_bodies)
        after_text, _ = decode_utf8(after_raw)
        changed = tuple(
            s for s in SHARED_SECTIONS
            if doc.sections[s].normalized_hash != expected_hashes[s]
        )
        return FilePlan(
            name=name,
            path=path,
            status="onboard",
            reason=("首次接入 · 草稿写入共享段与校验值" if changed
                    else "首次接入 · 正文已一致，补齐校验值"),
            before_raw=before_raw,
            after_raw=after_raw,
            diff=_unified_diff(name, doc.text, after_text),
            changed_sections=changed,
            mode_bits=mode_bits,
            project_preview=project_preview,
        )

    # 日常更新：先校验本地共享段是否被手改
    edited = []
    for sec_name in SHARED_SECTIONS:
        sec = doc.sections[sec_name]
        if sec.normalized_hash != sec.sha256:
            edited.append(f"{SECTION_LABELS[sec_name]}（{sec_name}）")
    if edited:
        return FilePlan(
            name=name,
            path=path,
            status="blocked",
            reason=f"共享段检测到本地修改：{'、'.join(edited)}；请将本地例外移入项目专有段或回到主文件维护",
            before_raw=before_raw,
            after_raw=None,
            diff="",
            mode_bits=mode_bits,
            project_preview=project_preview,
        )

    changed = tuple(
        s for s in SHARED_SECTIONS
        if doc.sections[s].normalized_hash != expected_hashes[s]
    )
    if not changed:
        return FilePlan(
            name=name,
            path=path,
            status="unchanged",
            reason="已是最新，无需变更",
            before_raw=before_raw,
            after_raw=before_raw,
            diff="",
            changed_sections=(),
            mode_bits=mode_bits,
            project_preview=project_preview,
        )

    after_raw = _splice_sections(doc, source, changed, expected_bodies)
    after_text, _ = decode_utf8(after_raw)
    labels = "、".join(SECTION_LABELS[s] for s in changed)
    return FilePlan(
        name=name,
        path=path,
        status="update",
        reason=f"更新共享段：{labels}",
        before_raw=before_raw,
        after_raw=after_raw,
        diff=_unified_diff(name, doc.text, after_text),
        changed_sections=changed,
        mode_bits=mode_bits,
        project_preview=project_preview,
    )


def preview(
    root: Path,
    repo_paths,
    *,
    mode: str = "daily",
    catalog_file: Path | None = None,
    catalog_overrides=None,
) -> RulePlan:
    if mode not in ("daily", "onboard"):
        raise RuleError(f"未知同步模式：{mode}")
    root = Path(root).resolve()
    source = load_source(root)
    resolved_catalog_file, catalog_raw, anchor_paths = _resolve_anchor_paths(
        root,
        source,
        catalog_file=catalog_file,
        catalog_overrides=catalog_overrides,
    )
    plans = []
    seen = set()
    for raw_path in repo_paths:
        repo_path = Path(raw_path).resolve() if not linked(Path(raw_path)) else Path(raw_path)
        if repo_path in seen:
            continue
        seen.add(repo_path)
        try:
            rel_name = repo_path.relative_to(root).as_posix()
        except ValueError:
            plans.append(RepoPlan(
                repo_path=repo_path,
                rel_name=f"外部 / {repo_path.name}",
                toplevel=None,
                branch="",
                head="",
                files=(),
                status="excluded",
                reason="外部目录项目暂不参与规则同步",
            ))
            continue

        try:
            toplevel, branch, head = _repo_snapshot(repo_path, root)
        except (RuleError, Stop, OSError) as exc:
            plans.append(RepoPlan(
                repo_path=repo_path,
                rel_name="根仓库 /" if rel_name == "." else rel_name,
                toplevel=None,
                branch="",
                head="",
                files=(),
                status="excluded",
                reason=str(exc),
            ))
            continue

        file_plans = [
            _plan_file(repo_path, name, source, mode, anchor_paths=anchor_paths)
            for name in TARGET_NAMES
        ]
        blocked = [fp for fp in file_plans if fp.status == "blocked"]
        if blocked:
            # 同仓两份文件先全部检查，任一不通过则两份都不写
            normalized = []
            for fp in file_plans:
                if fp.actionable:
                    normalized.append(FilePlan(
                        name=fp.name, path=fp.path, status="skipped",
                        reason="同仓另一文件未通过检查，整仓暂缓",
                        before_raw=fp.before_raw, after_raw=None, diff="",
                        changed_sections=(), mode_bits=fp.mode_bits,
                        project_preview=fp.project_preview,
                    ))
                else:
                    normalized.append(fp)
            reason = "；".join(f"{fp.name}: {fp.reason}" for fp in blocked)
            plans.append(RepoPlan(repo_path, rel_name, toplevel, branch, head, tuple(normalized), "blocked", reason))
        elif any(fp.actionable for fp in file_plans):
            plans.append(RepoPlan(repo_path, rel_name, toplevel, branch, head, tuple(file_plans), "ready"))
        else:
            plans.append(RepoPlan(repo_path, rel_name, toplevel, branch, head, tuple(file_plans), "unchanged", "已是最新"))

    return RulePlan(
        root=root,
        mode=mode,
        source=source,
        repos=tuple(plans),
        catalog_file=resolved_catalog_file,
        catalog_raw=catalog_raw,
    )


def _atomic_write(path: Path, data: bytes, mode_bits: int | None):
    parent = path.parent
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, mode_bits if mode_bits is not None else 0o644)
        os.replace(tmp_path, path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _check_catalog_unchanged(plan: RulePlan) -> str | None:
    if plan.catalog_raw is None:
        return None
    if plan.catalog_file is None:
        return "地址清单路径无效，请重新预览"
    try:
        current_raw = catalog.read_raw(plan.catalog_file)
    except (Stop, OSError) as exc:
        return f"地址清单已失效：{exc}"
    if current_raw != plan.catalog_raw:
        return "预览后地址清单已发生变化，请重新预览"
    return None


def apply(plan: RulePlan, selected_paths=None) -> RuleReport:
    selected = (
        {Path(p) for p in selected_paths}
        if selected_paths is not None
        else {rp.repo_path for rp in plan.repos if rp.actionable}
    )

    # 确认时复核主规则来源与地址清单
    try:
        current_source = load_source(plan.root)
    except (RuleError, Stop, OSError) as exc:
        return RuleReport(plan.mode, True, f"主规则文件已失效，已中止：{exc}", ())
    if (current_source.common_hash != plan.source.common_hash
            or current_source.dev_hash != plan.source.dev_hash):
        return RuleReport(plan.mode, True, "预览后主规则共享段已发生变化，请重新预览", ())
    cat_err = _check_catalog_unchanged(plan)
    if cat_err is not None:
        return RuleReport(plan.mode, True, cat_err, ())

    results: list[FileResult] = []
    for rp in plan.repos:
        if rp.repo_path not in selected or not rp.actionable:
            continue

        # 每次写仓前复核来源与地址清单未变
        try:
            now_source = load_source(plan.root)
            if (now_source.common_hash != plan.source.common_hash
                    or now_source.dev_hash != plan.source.dev_hash):
                return RuleReport(plan.mode, True, "同步期间主规则共享段发生变化，已中止剩余仓库", tuple(results))
        except (RuleError, Stop, OSError) as exc:
            return RuleReport(plan.mode, True, f"同步期间主规则文件失效，已中止剩余仓库：{exc}", tuple(results))
        cat_err = _check_catalog_unchanged(plan)
        if cat_err is not None:
            return RuleReport(plan.mode, True, f"同步期间{cat_err}，已中止剩余仓库", tuple(results))

        # 复核目标仓库身份、分支、HEAD
        try:
            toplevel, branch, head = _repo_snapshot(rp.repo_path, plan.root)
            if (toplevel, branch, head) != (rp.toplevel, rp.branch, rp.head):
                raise RuleError("预览后仓库分支、HEAD 或目录状态已变化，请重新预览")
        except (RuleError, Stop, OSError) as exc:
            for fp in rp.files:
                results.append(FileResult(rp.repo_path, rp.rel_name, fp.name, "skipped", str(exc)))
            continue

        # 写前完整复核同仓两份文件
        verified: list[tuple[FilePlan, Path]] = []
        guard_error = None
        for fp in rp.files:
            try:
                state, path = _exact_entry_state(rp.repo_path, fp.name)
                _git_file_guard(rp.repo_path, fp.name)
                if fp.before_raw is None:
                    if state != "missing":
                        raise RuleError(f"预览后 {fp.name} 已被创建，请重新预览")
                else:
                    if state != "exists":
                        raise RuleError(f"预览后 {fp.name} 已不存在，请重新预览")
                    if path.read_bytes() != fp.before_raw:
                        raise RuleError(f"预览后 {fp.name} 内容已变化，请重新预览")
                verified.append((fp, path))
            except (RuleError, Stop, OSError) as exc:
                guard_error = str(exc)
                break

        if guard_error is not None:
            for fp in rp.files:
                results.append(FileResult(rp.repo_path, rp.rel_name, fp.name, "skipped", guard_error))
            continue

        # 逐文件原子写入；若第二份失败，明确记录已成功和失败项
        for fp, path in verified:
            if not fp.actionable:
                results.append(FileResult(rp.repo_path, rp.rel_name, fp.name, "unchanged", fp.reason))
                continue
            try:
                _atomic_write(path, fp.after_raw, fp.mode_bits)
                results.append(FileResult(rp.repo_path, rp.rel_name, fp.name, "written", fp.reason))
            except OSError as exc:
                results.append(FileResult(rp.repo_path, rp.rel_name, fp.name, "failed", f"写入失败：{exc}"))

    return RuleReport(plan.mode, False, "", tuple(results))


@dataclass(frozen=True)
class EditableRuleDoc:
    root: Path
    repo_path: Path
    name: str
    path: Path
    is_source: bool
    label: str
    editable: bool
    can_create_template: bool
    reason: str
    before_raw: bytes | None
    doc: ParsedDoc | None
    mode_bits: int | None
    sections_lf: dict[str, str]
    editable_sections: tuple[str, ...]
    toplevel: Path | None = None
    branch: str = ""
    head: str = ""


def _strip_one_eol(text_lf: str) -> str:
    return text_lf[:-1] if text_lf.endswith("\n") else text_lf


def _root_git_guard(root: Path, name: str):
    """仅当工作目录本身就是有效独立 Git 仓库根时执行文件级 Git 保护检查。"""
    git_entry = root / ".git"
    if not git_entry.exists() or linked(git_entry) or inside_worktree(root):
        return
    try:
        toplevel = Path(run(root, "rev-parse", "--show-toplevel")).resolve()
    except (Stop, OSError):
        return
    if toplevel != root.resolve():
        return
    _git_file_guard(root, name)


def _doc_sections_lf(doc: ParsedDoc) -> dict[str, str]:
    return {
        name: _strip_one_eol(normalize_lf(doc.sections[name].body))
        for name in SECTIONS
    }


def load_editable_doc(root: Path, repo_path: Path, name: str, *,
                      is_source: bool = False, label: str = "") -> EditableRuleDoc:
    root = Path(root).resolve()
    repo_path = Path(repo_path).resolve() if not linked(Path(repo_path)) else Path(repo_path)
    display = label or ("主规则 · " + SOURCE_NAME if is_source else f"{repo_path.name} · {name}")
    editable_sections = SECTIONS if is_source else ("PROJECT",)
    toplevel, branch, head = None, "", ""

    def blocked(reason, *, before_raw=None, doc=None, mode_bits=None,
                can_create_template=False, sections_lf=None):
        return EditableRuleDoc(
            root=root, repo_path=repo_path, name=name, path=repo_path / name,
            is_source=is_source, label=display, editable=False,
            can_create_template=can_create_template, reason=reason,
            before_raw=before_raw, doc=doc, mode_bits=mode_bits,
            sections_lf=sections_lf or {}, editable_sections=editable_sections,
            toplevel=toplevel, branch=branch, head=head,
        )

    try:
        if is_source:
            if not root.is_dir() or linked(root):
                raise RuleError("工作目录不可用或为链接")
            state, path = _exact_entry_state(root, SOURCE_NAME)
            _root_git_guard(root, SOURCE_NAME)
        else:
            toplevel, branch, head = _repo_snapshot(repo_path, root)
            state, path = _exact_entry_state(repo_path, name)
            _git_file_guard(repo_path, name)
    except (RuleError, Stop, OSError) as exc:
        return blocked(str(exc))

    if state == "missing":
        if is_source:
            tpl_doc = parse_document(EXAMPLE_TEMPLATE.encode("utf-8"), is_source=True)
            return blocked(
                f"未找到主规则文件 {path}，可点击「使用示例模板创建」后编辑并保存",
                can_create_template=True,
                sections_lf=_doc_sections_lf(tpl_doc),
            )
        return blocked(f"{name} 尚未创建，请先通过「同步规则」首次接入创建三段式文件")

    try:
        before_raw = path.read_bytes()
        mode_bits = stat.S_IMODE(path.lstat().st_mode)
    except OSError as exc:
        return blocked(f"读取失败：{exc}")

    try:
        doc = parse_document(before_raw, is_source=is_source)
    except (UnpartitionedError, RuleError) as exc:
        return blocked(str(exc), before_raw=before_raw, mode_bits=mode_bits)

    sections_lf = _doc_sections_lf(doc)
    if not is_source:
        if not doc.has_hashes:
            return blocked(
                "校验缺失，请先通过「同步规则（首次接入模式）」补齐校验值",
                before_raw=before_raw, doc=doc, mode_bits=mode_bits, sections_lf=sections_lf,
            )
        edited = [
            f"{SECTION_LABELS[s]}（{s}）"
            for s in SHARED_SECTIONS
            if doc.sections[s].normalized_hash != doc.sections[s].sha256
        ]
        if edited:
            return blocked(
                f"共享段检测到本地修改：{'、'.join(edited)}；请先核对或恢复共享段后再编辑专有段",
                before_raw=before_raw, doc=doc, mode_bits=mode_bits, sections_lf=sections_lf,
            )

    return EditableRuleDoc(
        root=root, repo_path=repo_path, name=name, path=path,
        is_source=is_source, label=display, editable=True,
        can_create_template=False, reason="",
        before_raw=before_raw, doc=doc, mode_bits=mode_bits,
        sections_lf=sections_lf, editable_sections=editable_sections,
        toplevel=toplevel, branch=branch, head=head,
    )


def build_edited_bytes(entry: EditableRuleDoc, updated_sections_lf: dict[str, str]) -> tuple[bytes, str]:
    """根据编辑内容构造新文件字节与 unified diff，并严格校验三段式结构与共享段不变量。"""
    if entry.before_raw is None:
        if not entry.is_source or not entry.can_create_template:
            raise RuleError("当前文件不允许模板创建")
        eol = "\n"
        blocks = [
            _make_marker_block(name, updated_sections_lf.get(name, ""), eol, include_sha=False)
            for name in SECTIONS
        ]
        after_raw = (eol.join(blocks)).encode("utf-8")
        parse_document(after_raw, is_source=True)
        after_text = after_raw.decode("utf-8")
        return after_raw, _unified_diff(entry.name, "", after_text)

    if not entry.editable or entry.doc is None:
        raise RuleError(entry.reason or "当前文件为只读状态，不可保存")

    doc = entry.doc
    text = doc.text
    changed = [
        name for name in entry.editable_sections
        if normalize_lf(updated_sections_lf.get(name, "")) != entry.sections_lf.get(name, "")
    ]
    if not changed:
        return entry.before_raw, ""

    # 从后往前替换 body_start..end_start，绝不触碰 BEGIN / SHA256 / END 行及未改动段
    for name in sorted(changed, key=lambda s: doc.sections[s].body_start, reverse=True):
        sec = doc.sections[name]
        replacement = _format_section_body(updated_sections_lf.get(name, ""), doc.eol)
        text = text[:sec.body_start] + replacement + text[sec.end_start:]

    encoded = text.encode("utf-8")
    after_raw = (b"\xef\xbb\xbf" + encoded) if doc.has_bom else encoded
    new_doc = parse_document(after_raw, is_source=entry.is_source)

    # 子仓写回不变量：COMMON / DEVELOPMENT 正文、SHA256 注释与区间外字节必须完全一致
    if not entry.is_source:
        for sec_name in SHARED_SECTIONS:
            old_sec = doc.sections[sec_name]
            new_sec = new_doc.sections[sec_name]
            if old_sec.sha256 != new_sec.sha256:
                raise RuleError(f"安全校验拦截：{sec_name} 校验注释发生变化")
            if doc.text[old_sec.begin_start:old_sec.end_finish] != new_doc.text[new_sec.begin_start:new_sec.end_finish]:
                raise RuleError(f"安全校验拦截：{sec_name} 共享段内容发生变化")
        old_p = doc.sections["PROJECT"]
        new_p = new_doc.sections["PROJECT"]
        if doc.text[:old_p.body_start] != new_doc.text[:new_p.body_start]:
            raise RuleError("安全校验拦截：专有段之前的内容发生变化")
        if doc.text[old_p.end_start:] != new_doc.text[new_p.end_start:]:
            raise RuleError("安全校验拦截：专有段之后的内容发生变化")

    after_text, _ = decode_utf8(after_raw)
    return after_raw, _unified_diff(entry.name, doc.text, after_text)


def save_edited_doc(entry: EditableRuleDoc, updated_sections_lf: dict[str, str]) -> tuple[bytes, str]:
    """写前复核仓库边界、Git 状态与磁盘原文并发变动，原子写回。"""
    if entry.is_source:
        if not entry.root.is_dir() or linked(entry.root):
            raise RuleError("工作目录不可用或为链接")
        state, path = _exact_entry_state(entry.root, SOURCE_NAME)
        _root_git_guard(entry.root, SOURCE_NAME)
    else:
        toplevel, branch, head = _repo_snapshot(entry.repo_path, entry.root)
        if (toplevel, branch, head) != (entry.toplevel, entry.branch, entry.head):
            raise RuleError("打开后仓库分支、HEAD 或目录状态已变化，请重新载入后再保存")
        state, path = _exact_entry_state(entry.repo_path, entry.name)
        _git_file_guard(entry.repo_path, entry.name)

    if entry.before_raw is None:
        if state != "missing":
            raise RuleError(f"保存前 {entry.name} 已被外部创建，请重新载入")
    else:
        if state != "exists":
            raise RuleError(f"保存前 {entry.name} 已不存在，请重新载入")
        if path.read_bytes() != entry.before_raw:
            raise RuleError(f"保存前 {entry.name} 已被外部修改，请重新载入后再保存")

    after_raw, diff_text = build_edited_bytes(entry, updated_sections_lf)
    if entry.before_raw is not None and after_raw == entry.before_raw:
        return after_raw, ""
    _atomic_write(path, after_raw, entry.mode_bits)
    return after_raw, diff_text
