"""本机账号和逐仓绑定。只记录登录名和路径。"""
import hashlib
import json
import re
from pathlib import Path

from manifest import ssh_url
from relay import Identity, Stop

DEFAULT = "*"


def owner(url):
    match = re.fullmatch(r"git@github\.com:([^/]+)/[^/]+", ssh_url(url), re.I)
    return match[1].casefold() if match else ""


def binding(path, url):
    remote = ssh_url(url).casefold() if owner(url) else url
    return hashlib.sha256(f"{path}\0{remote}".encode()).hexdigest()


class Accounts:
    def __init__(self, settings):
        self.settings = settings
        data = json.loads(settings.value("accounts_v1", "{}"))
        self.keys = data.get("keys", {})
        self.pins = data.get("pins", {})
        self.removed = set(data.get("removed", []))
        self.legacy = settings.value("key", "")

    def save(self):
        data = dict(keys=self.keys, pins=self.pins, removed=sorted(self.removed))
        self.settings.setValue("accounts_v1", json.dumps(data, ensure_ascii=False))
        self.settings.setValue("key", self.legacy)

    def replace(self, rows):
        keys = {}
        for name, filename in rows:
            login = name.strip().casefold()
            if not login and not filename.strip():
                continue
            if not re.fullmatch("[a-z0-9][a-z0-9-]{0,38}", login) or login in keys:
                raise Stop("请填写有效且不重复的 GitHub 登录名")
            file = Path(filename.strip()).expanduser()
            if not file.is_absolute() or not file.is_file() or file.suffix.lower() == ".pub":
                raise Stop(f"请为 {login} 选择有效私钥，不能使用 .pub 公钥")
            if str(file.resolve()) in keys.values():
                raise Stop("不同账号请选择各自的私钥")
            keys[login] = str(file.resolve())
        self.removed = (self.removed | self.keys.keys()) - keys.keys()
        self.keys = keys
        self.save()

    def selected(self, path, url):
        return self.pins.get(binding(path, url), "")

    def add_verified(self, login, filename):
        path = str(filename.resolve())
        if login in self.keys and self.keys[login] != path:
            raise Stop("该账号已有其他密钥，未更改绑定。请在管理账号中手动更换")
        if any(k != login and p == path for k, p in self.keys.items()):
            raise Stop("该私钥已绑定其他账号，请先核对")
        self.keys[login] = path
        self.removed.discard(login)
        self.save()

    def bind(self, path, url, selection):
        k = binding(path, url)
        if selection:
            self.pins[k] = selection
        else:
            self.pins.pop(k, None)
        self.save()

    def identity(self, path, url, selection=None):
        selection = self.selected(path, url) if selection is None else selection
        login = selection or owner(url)
        protected = frozenset(Path(p).resolve() for p in [*self.keys.values(), self.legacy] if p)
        if login in self.keys:
            return Identity(login, self.keys[login], protected, github=bool(owner(url)))
        if login != DEFAULT and (selection or login in self.removed or (login and self.keys)):
            return Identity(login, "", protected)
        return Identity("", self.legacy, protected)

    def options(self, path, url):
        auto = self.identity(path, url, "")
        options = [("自动 · " + auto.label, ""), ("默认凭证", DEFAULT)]
        options.extend((login, login) for login in self.keys)
        current = self.selected(path, url)
        if current and current != DEFAULT and current not in self.keys:
            options.append(("已移除 · " + current, current))
        return options
