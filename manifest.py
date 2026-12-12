"""跨设备传递相对路径和 SSH 仓库定位信息。"""
import json
import re
from pathlib import Path, PureWindowsPath

from relay import Stop, inside_worktree, linked, run


def ssh_url(url):
    match = re.fullmatch(r"(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)"
                         r"([\w-]+/[\w.-]+?)(?:\.git)?/?", url, re.I)
    return f"git@github.com:{match[1]}.git" if match else url


def same_remote(left, right):
    a, b = ssh_url(left), ssh_url(right)
    return a == b or (a.startswith("git@github.com:") and a.casefold() == b.casefold())


def validate_path(rel):
    if rel != "." and any(
        not part or part.endswith((" ", ".")) or part.casefold() == ".git"
        or re.search(r'[\\:*?"<>|\x00-\x1f]', part) or PureWindowsPath(part).is_reserved()
        for part in rel.split("/")
    ):
        raise Stop(f"不安全的相对路径 · {rel}")


def validate(entries):
    if not isinstance(entries, list) or not entries:
        raise Stop("清单需要包含至少一个仓库")
    names = set()
    for item in entries:
        if (not isinstance(item, dict) or set(item) != {"path", "url", "branch"}
                or not all(isinstance(v, str) and v for v in item.values())):
            raise Stop("清单格式不正确")
        rel, url, branch = item["path"], item["url"], item["branch"]
        validate_path(rel)
        if rel.casefold() in names:
            raise Stop(f"重复的目录 · {rel}")
        names.add(rel.casefold())
        host = r"(?:[\w.][\w.-]*@)?[\w][\w.-]*"
        if not re.fullmatch(rf"(?:ssh://{host}(?::\d+)?/|{host}:)[\w./~+-]+", url) or (
                re.match(r"^[a-zA-Z]:", url) or ".." in url.replace(":", "/").split("/")
                or ("://" in url and not url.startswith("ssh://"))):
            raise Stop(f"{rel} 需要无口令的 SSH 地址，例如 git@host:team/project.git")
        if branch.startswith("-") or "\0" in branch:
            raise Stop("无效的分支名称")
        run(None, "check-ref-format", "refs/heads/" + branch)
    return sorted(entries, key=lambda e: len(Path(e["path"]).parts))


def export(root, repos):
    entries = [{"path": r.path.relative_to(root).as_posix(), "url": ssh_url(r.url),
                "branch": r.target} for r in repos]
    return json.dumps(validate(entries), indent=2, ensure_ascii=False)


def restore(root, entries, key, notify):
    root = root.resolve(strict=True)
    failed = set()
    for item in validate(entries):
        path = root / item["path"]
        try:
            if failed.intersection(path.parents):
                raise Stop("父目录恢复失败，跳过子仓库")
            for part in (path, *path.parents):
                if part == root:
                    break
                if linked(part):
                    raise Stop("目录包含链接")
            if path.resolve() != path or not path.is_relative_to(root):
                raise Stop("清单目录越界")
            if inside_worktree(path):
                raise Stop("目标位于关联工作树内，已跳过")
            if path.exists() and any(path.iterdir()):
                if (path / ".git").is_dir() and not linked(path / ".git") and same_remote(
                        run(path, "config", "--get", "remote.origin.url", optional=True), item["url"]):
                    notify(path, "已有匹配仓库，未修改")
                    continue
                raise Stop("目录非空或仓库不匹配，未覆盖")
            path.parent.mkdir(parents=True, exist_ok=True)
            identity = key[item["path"]] if isinstance(key, dict) else key
            run(path.parent, "clone", "--no-recurse-submodules", "--branch", item["branch"],
                "--", item["url"], str(path), key=identity, timeout=900)
            notify(path, "克隆完成")
        except (OSError, Stop) as e:
            failed.add(path)
            notify(path, e)
