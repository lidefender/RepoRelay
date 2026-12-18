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

    @property
    def url(self):
        return f"git@github.com:{self.slug}.git"

    def target(self, root):
        if self.location == "root":
            return root
        if self.location == "sibling":
            return root.parent / SIBLING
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
        for name, address in repos.items():
            manifest.validate_path(name)
            if name == "." or not isinstance(address, str):
                raise Stop(f"无效目录或地址 · {name}")
            slug = slug_for(address)
            remote = slug.casefold()
            if remote.split("/")[0] != login.casefold():
                raise Stop(f"地址所有者与账号不一致 · {name}")
            # 兼容最初没有 locations 的清单，只有这两组允许特殊位置。
            location = SPECIAL.get((name, remote), "child")
            if locations.get(name, location) != location or (remote == ROOT and location != "root"):
                raise Stop(f"不支持的仓库位置 · {name}")
            pathkey = unicodedata.normalize("NFC", name).casefold()
            if pathkey in paths or remote in remotes:
                raise Stop(f"目录或仓库地址重复 · {name}")
            paths.add(pathkey)
            remotes.add(remote)
            entries.append(Entry(name, slug, location))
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


def check_path(root, entry):
    path = entry.target(root)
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


def state(root, entry):
    path = check_path(root, entry)
    if not path.exists() or not any(path.iterdir()):
        return MISSING
    meta = path / ".git"
    if meta.is_dir() and not linked(meta):
        url = run(path, "config", "--get-all", "remote.origin.url", optional=True)
        if manifest.same_remote(url, entry.url):
            return MATCH
        raise Stop("已有仓库地址不匹配")
    raise Stop("目录非空，未覆盖")


def assess(root, book, ignored=()):
    """离线分类，单个路径异常不会妨碍其他仓库。"""
    entries = [e for e in book.entries if e.target(root) not in ignored]
    def classify(entry):
        try:
            return state(root, entry)
        except (Stop, OSError) as exc:
            return f"需要核对 · {exc}"
    with ThreadPoolExecutor(max_workers=LOCAL_WORKERS) as pool:
        return dict(zip(entries, pool.map(classify, entries)))


def _clone(root, entry, key):
    path = check_path(root, entry)
    if state(root, entry) == MATCH:
        return "已有匹配仓库，未修改"
    key.check()
    if entry.location == "child":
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
    check_path(root, entry)
    if run(path.parent, "ls-remote", "--get-url", entry.url) != entry.url:
        raise Stop("Git 配置改写了清单地址，请先核对")
    # 不指定 --branch，让 Git 检出远端 HEAD 指向的分支。
    run(path.parent, "clone", "--no-recurse-submodules", "--", entry.url, str(path),
        key=key, timeout=900)
    if state(root, entry) != MATCH:
        raise Stop("克隆后地址未能核实")
    ref = run(path, "symbolic-ref", "--short", "HEAD")
    head = run(path, "rev-parse", "--verify", "-q", "HEAD", optional=True)
    if not head or head != run(path, "rev-parse", "refs/remotes/origin/" + ref):
        raise Stop("默认分支为空或检出未核实，请手动检查")
    return f"克隆完成 · {ref}"


def restore(root, book, keys, notify):
    if read_raw(book.file) != book.raw:
        raise Stop("预览后地址清单已变化，请重新扫描")
    targets = {e.target(root): e for e in book.entries if e in keys}
    failed = set()

    def action(path):
        if failed.intersection(path.parents):
            raise Stop("父仓库恢复失败，跳过子仓库")
        entry = targets[path]
        return _clone(root, entry, keys[entry])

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
    name = repo.path.relative_to(root).as_posix()
    manifest.validate_path(name)
    if name == "." or slug.casefold() == ROOT or (name, slug.casefold()) in SPECIAL:
        raise Stop("项目路径与特殊目录冲突")
    for account in data.values():
        mapping = account["repositories"]
        for existing, address in mapping.items():
            same = manifest.same_remote(address, repo.url)
            if existing == name and same:
                return False
            if unicodedata.normalize("NFC", existing).casefold() == unicodedata.normalize("NFC", name).casefold():
                raise Stop("清单中同一目录已指向其他仓库，未覆盖")
            if same:
                raise Stop(f"清单中此地址已登记在 {existing}，未重复添加")
    owner = slug.split("/")[0]
    login = next((k for k in data if k.casefold() == owner.casefold()), owner)
    group = data.setdefault(login, {"repositories": {}})
    group["repositories"][name] = "https://github.com/" + slug
    group["updated"] = date.today().isoformat()
    return True


def _write(root, data, expected):
    file = root / FILENAME
    content = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _, entries = parse(content)
    temp = tempfile.NamedTemporaryFile(dir=root, delete=False, prefix=".reporelay-", suffix=".tmp")
    tmp = Path(temp.name)
    try:
        with temp:
            temp.write(content)
        if read_raw(file) != expected:
            raise Stop("清单在登记时有变动，未覆盖")
        os.replace(tmp, file)
    finally:
        tmp.unlink(missing_ok=True)
    return Book(file, content, entries)


def register(root, repo, expected):
    """项目发布核验后的登记，同时复用扫描登记的冲突检查。"""
    if read_raw(root / FILENAME) != expected:
        raise Stop("清单已被其他操作修改，未覆盖")
    data = _groups(expected)
    if not _add(data, root, repo, slug_for(repo.url)):
        return "地址清单已有相同记录"
    _write(root, data, expected)
    return f"已登记 {repo.path.relative_to(root).as_posix()} 到 {FILENAME}，请随根仓库同步"


def discover(root, book, repos):
    """只在已配置的工作区补录。扫描只核对本地 Git 配置，所有新增项一次写回。"""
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
        if path == root or not path.is_relative_to(root):
            continue
        try:
            slug = slug_for(repo.url)
        except Stop:
            continue
        name = path.relative_to(root).as_posix()
        try:
            if _add(data, root, repo, slug):
                added.append(name)
        except Stop as exc:
            messages.append(f"【{name}】未登记 · {exc}")
    if added:
        book = _write(root, data, expected)
        messages.append(f"已按本地远端配置登记 {len(added)} 个项目到 {FILENAME}，未联网核验 · " + "、".join(added))
    return book, messages
