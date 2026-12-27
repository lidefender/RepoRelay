"""只读检查预览范围内已提交的大文件。"""

import re
from dataclasses import dataclass
from pathlib import Path

from relay import MAX_SIZE, Repo, Stop, run


_ADVICE = "请确认是否保留大文件。不会自动改写历史，如需移除或改用 Git LFS，请先手动处理待推送的提交。"
_OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_LOCAL = ("--no-lazy-fetch", "--no-replace-objects")


@dataclass(frozen=True)
class LargeFile:
    repo_path: Path
    commit: str
    path: str
    size: int
    advice: str = _ADVICE

    @property
    def size_text(self):
        return f"{self.size / 1024**2:.2f} MiB（{self.size:,} 字节）"


@dataclass(frozen=True)
class LargeFileReport:
    repo_path: Path
    items: tuple[LargeFile, ...]

    @property
    def has_issues(self):
        return bool(self.items)

    @property
    def advice(self):
        return _ADVICE if self.items else ""

    @property
    def summary(self):
        if self.items:
            return f"{self.repo_path} · 待推送提交中有 {len(self.items)} 项超过 10 MiB，请确认后再推送"
        return f"{self.repo_path} · 待推送提交中未发现超过 10 MiB 的文件"


def _changes(raw):
    # -c 的每条记录有 N 个父模式、结果模式、N 个父对象、结果对象及状态。
    fields = iter(raw.split("\0"))
    commit = ""
    for field in fields:
        if not field:
            continue
        if _OID.fullmatch(field):
            commit = field
            continue
        header = field.lstrip("\n")
        parents = len(header) - len(header.lstrip(":"))
        parts = header[parents:].split()
        name = next(fields, "")
        if not commit or not parents or len(parts) != 2 * parents + 3 or not name:
            raise Stop(f"无法解析提交 {commit} 的文件记录 · {field!r}")
        if parts[parents] not in ("100644", "100755"):
            continue
        oid = parts[-2]
        if not _OID.fullmatch(oid):
            raise Stop(f"无法解析文件对象 · {commit} · {name}")
        if any(mode in ("100644", "100755") and old == oid
               for mode, old in zip(parts[:parents], parts[parents + 1:-2])):
            continue
        yield commit, name, oid


def _sizes(path, objects):
    if not objects:
        return {}
    data = "".join(oid + "\n" for oid in objects).encode("ascii")
    rows = run(path, *_LOCAL, "cat-file", "--batch-check", data=data).splitlines()
    if len(rows) != len(objects):
        raise Stop("Git 返回的文件对象数量不完整")
    sizes = {}
    for oid, row in zip(objects, rows):
        parts = row.split()
        if len(parts) != 3 or parts[:2] != [oid, "blob"] or not parts[2].isdigit():
            raise Stop(f"无法读取文件对象 · {oid} · {row}")
        sizes[oid] = int(parts[2])
    return sizes


def check_committed_large_files(repo: Repo, upstream: str = "") -> LargeFileReport:
    """upstream 为已获取的远端提交哈希，空值表示首次推送。"""
    path = repo.path
    try:
        if not repo.head:
            run(path, *_LOCAL, "rev-parse", "--git-dir")
            return LargeFileReport(path, ())
        if not _OID.fullmatch(repo.head) or (upstream and not _OID.fullmatch(upstream)):
            raise Stop("请提供完整的 Git 提交哈希")
        revision = f"{upstream}..{repo.head}" if upstream else repo.head
        raw = run(path, *_LOCAL, "log", "--raw", "-z", "--format=%H", "--root", "-c",
                  "--no-abbrev", "--no-renames", "--no-notes", "--no-show-signature",
                  "--no-color", "--no-ext-diff", "--no-textconv", revision, "--")
        changes = list(_changes(raw))
        sizes = _sizes(path, dict.fromkeys(oid for _, _, oid in changes))
        return LargeFileReport(path, tuple(
            LargeFile(path, commit, name, sizes[oid])
            for commit, name, oid in changes if sizes[oid] > MAX_SIZE))
    except UnicodeDecodeError as exc:
        raise Stop(f"{path} · 无法按 UTF-8 解析提交路径 · {exc}") from exc
    except (Stop, OSError) as exc:
        raise Stop(f"{path} · 已提交大文件检查失败 · {exc}") from exc
