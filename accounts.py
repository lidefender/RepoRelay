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
        self.gh = {str(x).strip().casefold() for x in data.get("gh", []) if str(x).strip()}
        raw_prefer = data.get("prefer", {})
        self.prefer = {
            str(k).strip().casefold(): v
            for k, v in raw_prefer.items()
            if v in ("ssh", "gh")
        }
        self.pins = data.get("pins", {})
        self.removed = set(data.get("removed", []))
        self.legacy = settings.value("key", "")

    @property
    def logins(self):
        ordered = list(self.keys)
        for login in sorted(self.gh):
            if login not in self.keys:
                ordered.append(login)
        return tuple(ordered)

    def transport(self, login):
        has_ssh = bool(self.keys.get(login))
        has_gh = login in self.gh
        if has_ssh and has_gh:
            return self.prefer.get(login, "ssh")
        if has_ssh:
            return "ssh"
        if has_gh:
            return "gh"
        return ""

    def save(self):
        data = dict(
            keys=self.keys,
            gh=sorted(self.gh),
            prefer={k: v for k, v in self.prefer.items() if k in self.keys and k in self.gh and v in ("ssh", "gh")},
            pins=self.pins,
            removed=sorted(self.removed),
        )
        self.settings.setValue("accounts_v1", json.dumps(data, ensure_ascii=False))
        self.settings.setValue("key", self.legacy)

    def replace(self, rows):
        keys = {}
        gh_set = set()
        prefer = {}
        seen = set()
        for row in rows:
            name = row[0]
            filename = row[1] if len(row) > 1 else ""
            use_gh = bool(row[2]) if len(row) > 2 else False
            pref = row[3] if len(row) > 3 else "ssh"
            login = name.strip().casefold()
            raw_key = filename.strip()
            if not login and not raw_key and not use_gh:
                continue
            if not re.fullmatch("[a-z0-9][a-z0-9-]{0,38}", login) or login in seen:
                raise Stop("请填写有效且不重复的 GitHub 登录名")
            if not raw_key and not use_gh:
                raise Stop(f"请为 {login} 至少配置 SSH 私钥或启用 gh 登录之一")
            seen.add(login)
            if raw_key:
                file = Path(raw_key).expanduser()
                if not file.is_absolute() or not file.is_file() or file.suffix.lower() == ".pub":
                    raise Stop(f"请为 {login} 选择有效私钥，不能使用 .pub 公钥")
                resolved = str(file.resolve())
                if resolved in keys.values():
                    raise Stop("不同账号请选择各自的私钥")
                keys[login] = resolved
            if use_gh:
                gh_set.add(login)
            if login in keys and login in gh_set:
                prefer[login] = "gh" if pref == "gh" else "ssh"
        old_all = set(self.keys) | set(self.gh)
        new_all = set(keys) | gh_set
        self.removed = (self.removed | old_all) - new_all
        self.keys = keys
        self.gh = gh_set
        self.prefer = prefer
        self.save()

    def selected(self, path, url):
        return self.pins.get(binding(path, url), "")

    def add_verified(self, login, filename):
        login = login.strip().casefold()
        path = str(filename.resolve())
        if login in self.keys and self.keys[login] != path:
            raise Stop("该账号已有其他密钥，未更改绑定。请在管理账号中手动更换")
        if any(k != login and p == path for k, p in self.keys.items()):
            raise Stop("该私钥已绑定其他账号，请先核对")
        self.keys[login] = path
        self.removed.discard(login)
        self.save()

    def add_verified_gh(self, login):
        login = login.strip().casefold()
        if not re.fullmatch("[a-z0-9][a-z0-9-]{0,38}", login):
            raise Stop(f"无效的 GitHub 登录名 · {login}")
        self.gh.add(login)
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
        if login in self.keys or login in self.gh:
            return Identity(
                login,
                self.keys.get(login, ""),
                protected,
                github=bool(owner(url)),
                gh=login in self.gh,
                transport=self.transport(login),
            )
        if login != DEFAULT and (selection or login in self.removed or (login and (self.keys or self.gh))):
            return Identity(login, "", protected)
        return Identity("", self.legacy, protected)

    def _option_label(self, login):
        has_ssh = login in self.keys
        has_gh = login in self.gh
        if has_ssh and has_gh:
            return f"{login} (SSH+gh)"
        if has_gh:
            return f"{login} (gh)"
        return login

    def options(self, path, url):
        auto = self.identity(path, url, "")
        options = [("自动 · " + auto.label, ""), ("默认凭证", DEFAULT)]
        options.extend((self._option_label(login), login) for login in self.logins)
        current = self.selected(path, url)
        if current and current != DEFAULT and current not in self.logins:
            options.append(("已移除 · " + current, current))
        return options
