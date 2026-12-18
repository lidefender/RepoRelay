"""用当前系统的 GitHub CLI 身份建私有仓库和查询可用远端。"""
import json
import os
import re
import subprocess
from pathlib import Path

import manifest
from relay import Stop, resource_path


def profile():
    return json.loads(resource_path("lidefender-code.json").read_text(encoding="utf-8"))


def gh(*args, login=""):
    env = dict(os.environ, GH_HOST="github.com", GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        if login:
            for var in ("GH_TOKEN", "GITHUB_TOKEN", "GH_DEBUG"):
                env.pop(var, None)
            auth = subprocess.run(["gh", "auth", "token", "--hostname", "github.com", "--user", login],
                input=b"", capture_output=True, timeout=20, env=env.copy(), creationflags=flags)
            if auth.returncode or not auth.stdout.strip():
                raise Stop(f"请先通过 gh auth login 登录 {login}，并确认 gh 支持按账号选择")
            env["GH_TOKEN"] = auth.stdout.decode().strip()
        result = subprocess.run(["gh", *args], input=b"", capture_output=True, timeout=90,
            env=env, creationflags=flags)
    except FileNotFoundError:
        raise Stop("请安装 GitHub CLI 并运行 gh auth login，也可填写已有远端地址")
    except subprocess.TimeoutExpired:
        raise Stop("GitHub 操作超时，请先核实远端是否已创建")
    if result.returncode:
        raise Stop(f"GitHub 操作失败，请检查 {login or '当前账号'} 的 gh 登录、权限和仓库名")
    return result.stdout.decode().strip()


def private_url(name):
    pattern = r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]{1,100}"
    if (not re.fullmatch(pattern, name) or name.lower().endswith(".git")
            or name.split("/")[-1] in {".", ".."}):
        raise Stop("请按 所有者/仓库名 填写，例如 lidefender/MyProject")
    return f"git@github.com:{name}.git"


def create_repo(name, login="", *, public=False):
    url = private_url(name)
    expected = name.split("/")[0].casefold()
    label = "公开" if public else "私有"
    if login and login.casefold() != expected:
        raise Stop(f"{label}仓库所有者与所选账号不符")
    if gh("api", "user", "--jq", ".login", login=login).casefold() != expected:
        raise Stop("请使用 gh auth login 登录所填写的个人账号")
    gh("repo", "create", name, "--public" if public else "--private", login=login)
    data = json.loads(gh("repo", "view", name, "--json", "nameWithOwner,isPrivate,sshUrl", login=login))
    if (data.get("isPrivate") is not (not public) or data["nameWithOwner"].casefold() != name.casefold()
            or data["sshUrl"].casefold() != url.casefold()):
        raise Stop(f"创建后未能核实{label}属性或仓库地址，已停止推送")


def create_private(name, login=""):
    create_repo(name, login, public=False)


def list_projects(login=""):
    owner = login or "lidefender"
    if login and gh("api", "user", "--jq", ".login", login=login).casefold() != login.casefold():
        raise Stop(f"GitHub CLI 返回的账号与 {login} 不符")
    rows = json.loads(gh("repo", "list", owner, "--limit", "1000",
                        "--json", "nameWithOwner,defaultBranchRef,isEmpty,isArchived", login=login))
    choices = {}
    for row in rows:
        name = row["nameWithOwner"]
        branch = (row.get("defaultBranchRef") or {}).get("name")
        if (name.lower().startswith(owner.casefold() + "/") and name.lower() != "lidefender/code"
                and branch and not row["isEmpty"] and not row["isArchived"]):
            try:
                choices[name if login else name.split("/", 1)[1]] = (private_url(name), branch)
            except Stop:
                continue
    return choices


def matched(choices, selected):
    config = profile()
    entries = [config["root"]]
    used = set()
    for child in config["children"]:
        name = selected.get(child["path"])
        if not name:
            continue
        if name not in choices or name in used:
            raise Stop("请选择有效且不重复的子仓库")
        used.add(name)
        url, branch = choices[name]
        entries.append(dict(child, url=url, branch=branch))
    return manifest.validate(entries)
