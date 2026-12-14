"""RepoRelay 的规则同步：把主仓库 CLAUDE.md 的两个共享段写入子仓库。

只处理本地文件，不调用模型、不联网、不修改 Git 索引。
"""
from __future__ import annotations

import difflib
import hashlib
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

import relay
from relay import Stop

SOURCE = "CLAUDE.md"
FILES = ("CLAUDE.md", "AGENTS.md")
SHARED = ("COMMON", "DEVELOPMENT")
ORDER = ("COMMON", "DEVELOPMENT", "PROJECT")
TITLES = {"COMMON": "# 通用规则", "DEVELOPMENT": "# 代码开发规则", "PROJECT": "# 项目专有规则"}
MARK = "REPORelay"
BOM = b"\xef\xbb\xbf"
DIGEST = re.compile(r"^<!-- " + MARK + r":([A-Z]+):SHA256=([0-9a-f]{64}) -->$")

TEMPLATE = f"""主文件的三个分区示例（{SOURCE}）：
<!-- {MARK}:COMMON:BEGIN -->
# 通用规则

跨项目通用的条款。
<!-- {MARK}:COMMON:END -->

<!-- {MARK}:DEVELOPMENT:BEGIN -->
# 代码开发规则

跨项目可复用的开发流程。
<!-- {MARK}:DEVELOPMENT:END -->

<!-- {MARK}:PROJECT:BEGIN -->
# 项目专有规则

仅适用于本工作区的规则。
<!-- {MARK}:PROJECT:END -->"""


def begin(name):
    return f"<!-- {MARK}:{name}:BEGIN -->"


def end(name):
    return f"<!-- {MARK}:{name}:END -->"


def comment(name, value):
    return f"<!-- {MARK}:{name}:SHA256={value} -->"


@dataclass(frozen=True)
class Section:
    name: str
    title: str
    body: tuple
    digest: str
    start: int
    stop: int


@dataclass(frozen=True)
class Document:
    path: Path
    raw: bytes
    bom: bool
    lines: tuple
    newline: str
    sections: dict


@dataclass(frozen=True)
class FilePlan:
    path: Path
    action: str
    before: str
    old: str = ""
    text: str = ""
    data: bytes = b""
    reason: str = ""
    changed: tuple = ()


@dataclass(frozen=True)
class RepoPlan:
    repo: relay.Repo
    source: Path
    source_sha: str
    files: tuple
    skip: str = ""

    @property
    def first(self):
        return not self.skip and any(f.action in ("create", "connect") for f in self.files)

    @property
    def writes(self):
        return () if self.skip else tuple(f for f in self.files
                                          if f.action in ("create", "connect", "update"))

    def kind(self):
        if self.skip:
            return "跳过"
        return "首次接入" if self.first else ("日常更新" if self.writes else "无需变更")

    def __str__(self):
        if self.skip:
            return "跳过 · " + self.skip
        parts = [_ACTION[f.action] + " " + f.path.name for f in self.files]
        return f"{self.kind()} · " + "、".join(parts)

    def report(self, name):
        """预览用的分段说明与差异。"""
        lines = [f"【{name}】{self.kind()}"]
        if self.skip:
            lines.append("  跳过 · " + self.skip)
            return lines
        for file in self.files:
            if file.action == "none":
                lines.append(f"  无需变更 {file.path.name}")
                continue
            lines.append(f"  {_ACTION[file.action]} {file.path.name} · "
                         + ("、".join(file.changed) + " 段" if file.changed else "结构对齐"))
            lines.extend(_diff(file.old, file.text))
        return lines


@dataclass(frozen=True)
class Result:
    message: str
    lines: tuple
    failed: bool = False

    def __str__(self):
        return self.message


_ACTION = {"create": "新建", "connect": "接入", "update": "更新", "none": "跳过", "skip": "跳过"}


def content(value):
    if value.endswith("\n"):
        value = value[:-1]
    return value[:-1] if value.endswith("\r") else value


def newline_of(lines):
    crlf = sum(1 for line in lines if line.endswith("\r\n"))
    count = sum(1 for line in lines if line.endswith("\n"))
    return "\r\n" if crlf and crlf * 2 >= count else "\n"


def split_lines(text):
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def sha(data):
    return hashlib.sha256(data).hexdigest()


def digest(title, body):
    """标题行起、段结束标记前那一行的行尾止，按 LF 归一后的 UTF-8 字节。"""
    return hashlib.sha256(("\n".join((title, *body)) + "\n").encode("utf-8")).hexdigest()


def parse(raw, path):
    bom = raw.startswith(BOM)
    try:
        text = (raw[len(BOM):] if bom else raw).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise Stop(f"{path.name} 不是 UTF-8 编码 · {exc.reason}") from exc
    lines = tuple(split_lines(text))
    found = []
    exact = {value: name for name in ORDER for value in (begin(name), end(name))}
    for index, line in enumerate(lines):
        value = content(line)
        if value in exact:
            found.append((value, index))
            continue
        if "elay:" in value and ("BEGIN" in value or "END" in value) \
                and value.lstrip().startswith("<!--"):
            raise Stop(f"{path.name} 第 {index + 1} 行的标记无法识别 · 请核对大小写与格式")
    if not found:
        raise Stop(f"{path.name} 未找到三段标记，请先完成首次整理")
    expected = [item for name in ORDER for item in (begin(name), end(name))]
    position = 0
    for value, index in found:
        if position >= len(expected) or value != expected[position]:
            raise Stop(f"{path.name} 第 {index + 1} 行的标记位置不符 · "
                       "三段需按 COMMON、DEVELOPMENT、PROJECT 顺序各出现一对")
        position += 1
    if position < len(expected):
        name = expected[position].split(":")[1]
        kind = "BEGIN" if expected[position].endswith("BEGIN -->") else "END"
        raise Stop(f"{path.name} 缺少 {name} 段的 {kind} 标记")
    marks = {value: index for value, index in found}
    sections = {}
    for name in ORDER:
        start, stop = marks[begin(name)], marks[end(name)]
        cursor, value = start + 1, ""
        if cursor < stop:
            match = DIGEST.match(content(lines[cursor]))
            if match and match.group(1) == name:
                value, cursor = match.group(2), cursor + 1
            elif "SHA256=" in content(lines[cursor]):
                raise Stop(f"{path.name} 第 {cursor + 1} 行的校验注释格式不符 · "
                           "需要 64 位小写十六进制")
        if cursor >= stop:
            raise Stop(f"{path.name} 的 {name} 段缺少标题")
        title = content(lines[cursor])
        if title != TITLES[name]:
            raise Stop(f"{path.name} 的 {name} 段标题应写作 {TITLES[name]} · 实际为 {title!r}")
        body = tuple(content(line) for line in lines[cursor + 1:stop])
        if name in SHARED and not any(part.strip() for part in body):
            raise Stop(f"{path.name} 的 {name} 段正文为空")
        sections[name] = Section(name, title, body, value, start, stop)
    return Document(path, raw, bom, lines, newline_of(lines), sections)


def read(path):
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise Stop(f"无法读取 {path.name} · {exc}") from exc
    return parse(raw, path)


def source(path):
    if relay.linked(path) or not path.is_file():
        raise Stop(f"缺少 {SOURCE} 或不是普通文件")
    return read(path)


def states(repo):
    """规则文件的 Git 状态。只有这两个文件会出现在结果里。"""
    raw = relay.run(repo.path, "status", "--porcelain", "-z", "--ignored", "--", *FILES)
    found = {}
    for record in raw.split("\0"):
        if len(record) > 3 and record[:2] and record[2] == " ":
            name = record[3:]
            if name in FILES:
                found[name] = record[:2]
    return found


def blocked(code):
    if not code:
        return ""
    if code == "!!":
        return "已被 Git 忽略"
    if "U" in code:
        return "存在合并冲突"
    if "D" in code:
        return "已被删除，请先恢复"
    if code[0] not in (" ", "?"):
        return "有已暂存改动"
    return ""


def plan_file(doc, repo, name, code, entries):
    path = repo.path / name
    if relay.linked(path):
        raise Stop(f"{name} 是链接")
    if path.exists() and not path.is_file():
        raise Stop(f"{name} 不是普通文件")
    if name not in entries and name.casefold() in {item.casefold() for item in entries}:
        raise Stop(f"{name} 仅存在不同大小写的文件，请先改名")
    reason = blocked(code)
    if reason:
        raise Stop(f"{name} {reason}")
    if not path.exists():
        return _create(doc, path)
    current = read(path)
    for name_ in SHARED:
        section = current.sections[name_]
        if section.digest and section.digest != digest(section.title, section.body):
            raise Stop(f"{name} 的 {name_} 段校验值不符 · 请把本地例外移入项目专有段")
    present = [bool(current.sections[item].digest) for item in SHARED]
    if any(present) and not all(present):
        raise Stop(f"{name} 的共享段校验值不完整 · 请人工核对")
    return _update(doc, current, "connect" if not any(present) else "update")


def _create(doc, path):
    blocks = []
    for name in ORDER:
        if name in SHARED:
            section = doc.sections[name]
            blocks.append((name, section.title, section.body, digest(section.title, section.body)))
        else:
            blocks.append((name, TITLES[name], (), ""))
    lines = []
    for index, (name, title, body, value) in enumerate(blocks):
        if index:
            lines.append("")
        lines.append(begin(name))
        if value:
            lines.append(comment(name, value))
        lines.append(title)
        lines.extend(body)
        lines.append(end(name))
    newline = doc.newline
    text = newline.join(lines) + newline
    return FilePlan(path, "create", "", "", text,
                    (BOM if doc.bom else b"") + text.encode("utf-8"))


def _update(doc, current, action):
    out, changed, cursor = [], [], 0
    for name in ORDER:
        section = current.sections[name]
        out.extend(current.lines[cursor:section.start + 1])
        if name in SHARED:
            share = doc.sections[name]
            inner = [comment(name, digest(share.title, share.body)), share.title, *share.body]
            inner = [line + current.newline for line in inner]
            if tuple(inner) != current.lines[section.start + 1:section.stop]:
                changed.append(name)
            else:
                inner = current.lines[section.start + 1:section.stop]
        else:
            inner = current.lines[section.start + 1:section.stop]
        out.extend(inner)
        out.extend(current.lines[section.stop:section.stop + 1])
        cursor = section.stop + 1
    out.extend(current.lines[cursor:])
    if action == "connect":
        changed = list(SHARED)
    elif not changed:
        action = "none"
    text = "".join(out)
    return FilePlan(current.path, action, sha(current.raw), "".join(current.lines), text,
                    (BOM if current.bom else b"") + text.encode("utf-8"),
                    "", tuple(changed))


def preview(doc, repo):
    code = states(repo)
    entries = set(os.listdir(repo.path))
    files, skipped = [], []
    for name in FILES:
        try:
            files.append(plan_file(doc, repo, name, code.get(name, ""), entries))
        except Stop as exc:
            skipped.append(str(exc))
    if skipped:
        return RepoPlan(repo, doc.path, sha(doc.raw), tuple(files), "；".join(skipped))
    return RepoPlan(repo, doc.path, sha(doc.raw), tuple(files))


def execute(plan):
    if plan.skip:
        raise Stop(plan.skip)
    try:
        raw = plan.source.read_bytes()
    except OSError as exc:
        raise Stop(f"无法读取 {SOURCE} · {exc}") from exc
    if sha(raw) != plan.source_sha:
        raise Stop(f"{SOURCE} 在预览后已变化，请重新预览规则")
    if relay.inspect(plan.repo.path) != plan.repo:
        raise Stop("仓库状态在预览后已变化，请重新扫描")
    code = states(plan.repo)
    writes = plan.writes
    for file in writes:
        reason = blocked(code.get(file.path.name, ""))
        if reason:
            raise Stop(f"{file.path.name} {reason}，请重新预览")
        try:
            current = sha(file.path.read_bytes()) if file.path.is_file() else ""
        except OSError as exc:
            raise Stop(f"无法读取 {file.path.name} · {exc}") from exc
        if current != file.before:
            raise Stop(f"{file.path.name} 在预览后已变化，请重新预览")
    lines, failed = [], False
    for file in writes:
        try:
            _replace(file.path, file.data)
        except OSError as exc:
            failed = True
            lines.append(f"写入失败 {file.path.name} · {exc}")
        else:
            lines.append(f"{_ACTION[file.action]} {file.path.name}")
    return Result("；".join(lines) or "无需变更", tuple(lines or ["无需变更"]), failed)


def _replace(path, data):
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=".reporelay-", suffix=".tmp")
    tmp = Path(temp)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
        if path.exists():
            os.chmod(tmp, stat.S_IMODE(path.stat().st_mode))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _diff(before, after):
    rows = list(difflib.unified_diff(before.splitlines(), after.splitlines(),
                                     "现有", "新内容", n=1, lineterm=""))
    if len(rows) > 60:
        rows = rows[:60] + ["…（其余差异请在文件中核对）"]
    return [line if line.startswith(("+", "-", "@", "…")) else "    " + line for line in rows]