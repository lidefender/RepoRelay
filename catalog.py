"""工作区 GitHub 地址清单。地址与目录可同步，账号凭证只取本机配置。"""
from __future__ import annotations

import json
import os
import re
import tempfile
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import manifest
from relay import LOCAL_WORKERS, MAX_WORKERS, Stop, batch, inside_worktree, linked, run, ssh_url

FILENAME = "github-仓库地址.json"
ROOT = "lidefender/code"
SIBLING = "新代基础知识"
MISSING = "本地缺失"
MATCH = "已关联"
SPECIAL = {("code", ROOT): "root", (SIBLING, "lidefender/syntecclub"): "sibling"}


@dataclass(frozen=True)
class Entry:
    name: str
    slug: str
    location: str
    relative: str = ""

    @property
    def url(self):
        return f"git@github.com:{self.slug}.git"

    def target(self, root, overrides=None):
        if overrides and self in overrides:
            return overrides[self]
        if self.location == "root":
            return root
        if self.location == "sibling":
            return root.parent / SIBLING
        if self.location == "external":
            if not self.relative:
                return None
            return Path(os.path.normpath(os.path.join(str(root), *self.relative.split("/"))))
        return root / self.name


@dataclass(frozen=True)
class Book:
    file: Path
    raw: bytes
    entries: tuple[Entry, ...]


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise Stop(f"清单中有重复的键 · {key}")
        result[key] = value
    return result


def slug_for(url):
    match = re.fullmatch(r"git@github\.com:([a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_.-]{1,100})\.git",
                         ssh_url(url))
    if not match or match[1].split("/")[1] in {".", ".."}:
        raise Stop("清单仅支持标准 GitHub 仓库地址")
    return match[1]


def validate_relative(rel):
    if (not isinstance(rel, str) or not rel or "\\" in rel or rel.startswith("/")
            or rel.endswith("/") or re.match(r"^[A-Za-z]:", rel)):
        raise Stop(f"不安全的相对路径 · {rel}")
    normalized = os.path.normpath(rel).replace("\\", "/")
    if normalized != rel or not (normalized == ".." or normalized.startswith("../")):
        raise Stop(f"外部相对路径必须规范且位于工作目录外 · {rel}")
    tail = [part for part in rel.split("/") if part != ".."]
    if tail:
        manifest.validate_path("/".join(tail))
    return rel


def relative_external_path(root, path):
    """同盘符时计算相对于工作目录的 POSIX 路径；跨盘符返回空字符串。"""
    root_drive = os.path.splitdrive(str(root))[0].casefold()
    path_drive = os.path.splitdrive(str(path))[0].casefold()
    if root_drive != path_drive:
        return ""
    try:
        rel = os.path.relpath(str(path), str(root)).replace("\\", "/")
    except ValueError:
        return ""
    try:
        return validate_relative(rel)
    except Stop:
        return ""


def parse(raw):
    try:
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
    except ValueError as exc:
        raise Stop(f"地址清单不是有效的 UTF-8 JSON · {exc}") from exc
    if not isinstance(data, dict) or not data:
        raise Stop("地址清单需要按 GitHub 账号分组")
    owners, paths, remotes = set(), set(), set()
    entries = []
    for login, group in data.items():
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", login) or login.casefold() in owners:
            raise Stop(f"账号无效或重复 · {login}")
        owners.add(login.casefold())
        if not isinstance(group, dict) or not isinstance(group.get("repositories"), dict):
            raise Stop(f"{login} 缺少 repositories 映射")
        repos = group["repositories"]
        locations = group.get("locations", {})
        if not isinstance(locations, dict) or locations.keys() - repos.keys():
            raise Stop(f"{login} 的 locations 与仓库目录不匹配")
        relative = group.get("relative", {})
        if not isinstance(relative, dict) or relative.keys() - repos.keys():
            raise Stop(f"{login} 的 relative 与仓库目录不匹配")
        for name, address in repos.items():
            manifest.validate_path(name)
            if name == "." or not isinstance(address, str):
                raise Stop(f"无效目录或地址 · {name}")
            slug = slug_for(address)
            remote = slug.casefold()
            if remote.split("/")[0] != login.casefold():
                raise Stop(f"地址所有者与账号不一致 · {name}")
            # 兼容最初没有 locations 的清单，只有这两组允许特殊位置。
            default_loc = SPECIAL.get((name, remote), "child")
            location = locations.get(name, default_loc)
            if location != default_loc and location != "external":
                raise Stop(f"不支持的仓库位置 · {name}")
            if remote == ROOT and location != "root":
                raise Stop(f"不支持的仓库位置 · {name}")
            rel = ""
            if name in relative:
                if location != "external":
                    raise Stop(f"仅外部仓库允许设置 relative · {name}")
                rel = validate_relative(relative[name])
            pathkey = unicodedata.normalize("NFC", name).casefold()
            if pathkey in paths or remote in remotes:
                raise Stop(f"目录或仓库地址重复 · {name}")
            paths.add(pathkey)
            remotes.add(remote)
            entries.append(Entry(name, slug, location, rel))
    return data, tuple(entries)


def read_raw(file):
    if linked(file):
        raise Stop("地址清单不能是链接")
    if not file.exists():
        return None
    if not file.is_file():
        raise Stop("地址清单必须是普通文件")
    return file.read_bytes()


def load(file):
    raw = read_raw(file)
    return None if raw is None else Book(file, raw, parse(raw)[1])


def check_path(root, entry, target_override=None):
    path = target_override if target_override is not None else entry.target(root)
    if path is None:
        raise Stop("未指定本机目录")
    if entry.location == "external":
        if path == root or root.is_relative_to(path):
            raise Stop("目标路径与工作目录冲突")
        for part in (path, *path.parents):
            if linked(part) or (part.exists() and not part.is_dir()):
                raise Stop("目标是链接或文件")
        if path.resolve() != path:
            raise Stop("目标路径包含链接或无效")
        if inside_worktree(path):
            raise Stop("关联工作树不可恢复")
        return path
    base = root.parent if entry.location == "sibling" else root
    if entry.location == "sibling" and (root == base or path == root):
        raise Stop("同级目录与工作目录冲突")
    for part in (path, *path.parents):
        if linked(part) or (part.exists() and not part.is_dir()):
            raise Stop("目标是链接或文件")
        if part == base:
            break
    if path.resolve() != path or not path.is_relative_to(base):
        raise Stop("目标路径变化或越界")
    if inside_worktree(path):
        raise Stop("关联工作树不可恢复")
    return path


def state(root, entry, target_override=None, *, known_url=None):
    raw_target = target_override if target_override is not None else entry.target(root)
    if raw_target is None:
        return MISSING
    path = check_path(root, entry, target_override=target_override)
    if not path.exists() or not any(path.iterdir()):
        return MISSING
    meta = path / ".git"
    if meta.is_dir() and not linked(meta):
        url = (known_url if known_url is not None
               else run(path, "config", "--get-all", "remote.origin.url", optional=True))
        if manifest.same_remote(url, entry.url):
            return MATCH
        raise Stop("已有仓库地址不匹配")
    raise Stop("目录非空，未覆盖")


def assess(root, book, ignored=(), overrides=None, *, known_urls=None):
    """离线分类，单个路径异常不会妨碍其他仓库。"""
    def target_for(entry):
        return entry.target(root, overrides)

    entries = [e for e in book.entries if target_for(e) not in ignored]
    def classify(entry):
        try:
            target = target_for(entry)
            override = overrides.get(entry) if overrides else None
            url = known_urls.get(target) if known_urls and target is not None else None
            return state(root, entry, target_override=override, known_url=url)
        except (Stop, OSError) as exc:
            return f"需要核对 · {exc}"
    with ThreadPoolExecutor(max_workers=LOCAL_WORKERS) as pool:
        return dict(zip(entries, pool.map(classify, entries)))


def _clone(root, entry, key, target_override=None):
    path = check_path(root, entry, target_override=target_override)
    if state(root, entry, target_override=target_override) == MATCH:
        return "已有匹配仓库，未修改"
    key.check()
    if entry.location == "child" and path.is_relative_to(root):
        for parent in path.parents:
            if (parent / ".git").exists():
                spec = ":(top,literal)" + path.relative_to(parent).as_posix()
                head = run(parent, "rev-parse", "--verify", "-q", "HEAD", optional=True)
                if (run(parent, "ls-files", "-z", "--", spec)
                        or (head and run(parent, "ls-tree", "-z", head, "--", spec))):
                    raise Stop("父仓库仍跟踪目标目录，请先核对")
            if parent == root:
                break
    path.parent.mkdir(parents=True, exist_ok=True)
    check_path(root, entry, target_override=target_override)
    if run(path.parent, "ls-remote", "--get-url", entry.url) != entry.url:
        raise Stop("Git 配置改写了清单地址，请先核对")
    # 不指定 --branch，让 Git 检出远端 HEAD 指向的分支。
    run(path.parent, "clone", "--no-recurse-submodules", "--", entry.url, str(path),
        key=key, timeout=900)
    if state(root, entry, target_override=target_override) != MATCH:
        raise Stop("克隆后地址未能核实")
    ref = run(path, "symbolic-ref", "--short", "HEAD")
    head = run(path, "rev-parse", "--verify", "-q", "HEAD", optional=True)
    if not head or head != run(path, "rev-parse", "refs/remotes/origin/" + ref):
        raise Stop("默认分支为空或检出未核实，请手动检查")
    return f"克隆完成 · {ref}"


def restore(root, book, keys, notify, target_overrides=None):
    if read_raw(book.file) != book.raw:
        raise Stop("预览后地址清单已变化，请重新扫描")
    targets = {}
    for entry in book.entries:
        if entry not in keys:
            continue
        target = (target_overrides or {}).get(entry) or entry.target(root)
        if target is None:
            notify(root / entry.name, Stop(f"请先为 {entry.slug} 手动指定本机存放目录"))
            continue
        targets[target] = entry
    failed = set()

    def action(path):
        if failed.intersection(path.parents):
            raise Stop("父仓库恢复失败，跳过子仓库")
        entry = targets[path]
        return _clone(root, entry, keys[entry], target_override=path if entry.location == "external" else None)

    def done(path, value):
        if isinstance(value, Exception):
            failed.add(path)
        notify(path, value)
    batch(targets, action, done, workers=4)


def _groups(expected):
    if expected is None:
        return {"lidefender": {"repositories": {"code": "https://github.com/lidefender/code"},
                               "locations": {"code": "root"}}}
    return parse(expected)[0]


def _add(data, root, repo, slug):
    outside = not repo.path.is_relative_to(root)
    rel = ""
    if outside:
        name = repo.path.name
        rel = relative_external_path(root, repo.path)
        special_sibling = (repo.path == root.parent / SIBLING and (name, slug.casefold()) in SPECIAL)
    else:
        name = repo.path.relative_to(root).as_posix()
        special_sibling = False
    manifest.validate_path(name)
    if name == "." or slug.casefold() == ROOT or (not special_sibling and (name, slug.casefold()) in SPECIAL):
        raise Stop("项目路径与特殊目录冲突")
    existing_keys = set()
    for account in data.values():
        mapping = account["repositories"]
        for existing, address in mapping.items():
            same = manifest.same_remote(address, repo.url)
            if existing == name and same:
                return ""
            if same:
                if outside:
                    return ""
                raise Stop(f"清单中此地址已登记在 {existing}，未重复添加")
            existing_keys.add(unicodedata.normalize("NFC", existing).casefold())
            if not outside and unicodedata.normalize("NFC", existing).casefold() == unicodedata.normalize("NFC", name).casefold():
                raise Stop("清单中同一目录已指向其他仓库，未覆盖")
    if outside and unicodedata.normalize("NFC", name).casefold() in existing_keys:
        fallback = f"{slug.split('/')[0]}-{name}"
        manifest.validate_path(fallback)
        if unicodedata.normalize("NFC", fallback).casefold() in existing_keys:
            raise Stop("清单中同一目录已指向其他仓库，未覆盖")
        name = fallback
    owner = slug.split("/")[0]
    login = next((k for k in data if k.casefold() == owner.casefold()), owner)
    group = data.setdefault(login, {"repositories": {}})
    group["repositories"][name] = "https://github.com/" + slug
    if outside and not special_sibling:
        group.setdefault("locations", {})[name] = "external"
        if rel:
            group.setdefault("relative", {})[name] = rel
    elif special_sibling:
        group.setdefault("locations", {})[name] = "sibling"
    group["updated"] = date.today().isoformat()
    return name


def _write(root, data, expected, file=None):
    target = Path(file) if file is not None else root / FILENAME
    content = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _, entries = parse(content)
    temp = tempfile.NamedTemporaryFile(dir=target.parent, delete=False, prefix=".reporelay-", suffix=".tmp")
    tmp = Path(temp.name)
    try:
        with temp:
            temp.write(content)
        if read_raw(target) != expected:
            raise Stop("清单在登记时有变动，未覆盖")
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return Book(target, content, entries)


def register(root, repo, expected, *, file=None):
    """项目发布核验后的登记，同时复用扫描登记的冲突检查。"""
    target = Path(file) if file is not None else root / FILENAME
    if read_raw(target) != expected:
        raise Stop("清单已被其他操作修改，未覆盖")
    data = _groups(expected)
    added = _add(data, root, repo, slug_for(repo.url))
    if not added:
        return "地址清单已有相同记录"
    _write(root, data, expected, file=target)
    return f"已登记 {added} 到 {target.name}，请随根仓库同步"


def discover(root, book, repos, *, file=None):
    """只在已配置的工作区补录。扫描只核对本地 Git 配置，所有新增项一次写回。"""
    target = Path(file) if file is not None else (book.file if book is not None else root / FILENAME)
    root_repo = repos.get(root)
    code = root_repo and manifest.same_remote(root_repo.url, "git@github.com:lidefender/code.git")
    if book is None and not code:
        return None, []
    if book and any(e.location == "root" for e in book.entries) and not code:
        return book, ["根仓库与清单不匹配，未自动登记"]
    expected = book.raw if book else None
    data = _groups(expected)
    added, messages = [], []
    for path, repo in sorted(repos.items()):
        if path == root:
            continue
        try:
            slug = slug_for(repo.url)
        except Stop:
            continue
        label = path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path)
        try:
            name = _add(data, root, repo, slug)
            if name:
                added.append(name)
        except Stop as exc:
            messages.append(f"【{label}】未登记 · {exc}")
    if added:
        book = _write(root, data, expected, file=target)
        messages.append(f"已按本地远端配置登记 {len(added)} 个项目到 {target.name}，未联网核验 · " + "、".join(added))
    return book, messages
