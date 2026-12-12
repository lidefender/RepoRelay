"""用当前系统的 GitHub CLI 身份建私有仓库和查询可用远端。"""
import json
import os
import re
import subprocess
from pathlib import Path

import manifest
from relay import Stop


def profile():
    return json.loads(Path(__file__).with_name("lidefender-code.json").read_text(encoding="utf-8"))


def gh(*args):
    try:
        result = subprocess.run(["gh", *args], input=b"", capture_output=True, timeout=90,
            env=dict(os.environ, GH_HOST="github.com", GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1"),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except FileNotFoundError:
        raise Stop("请安装 GitHub CLI 并运行 gh auth login，也可填写已有远端地址")
    except subprocess.TimeoutExpired:
        raise Stop("GitHub 操作超时，请先核实远端是否已创建")
    if result.returncode:
        raise Stop("GitHub 操作失败，请检查 gh 登录、权限和仓库名。"
                   + result.stderr.decode(errors="replace")[:400])
    return result.stdout.decode().strip()


def private_url(name):
    pattern = r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]{1,100}"
    if (not re.fullmatch(pattern, name) or name.lower().endswith(".git")
            or name.split("/")[-1] in {".", ".."}):
        raise Stop("请按 所有者/仓库名 填写，例如 lidefender/MyProject")
    return f"git@github.com:{name}.git"


def create_private(name):
    url = private_url(name)
    if gh("api", "user", "--jq", ".login").casefold() != name.split("/")[0].casefold():
        raise Stop("请使用 gh auth login 登录所填写的个人账号")
    gh("repo", "create", name, "--private")
    data = json.loads(gh("repo", "view", name, "--json", "nameWithOwner,isPrivate,sshUrl"))
    if (data.get("isPrivate") is not True or data["nameWithOwner"].casefold() != name.casefold()
            or data["sshUrl"].casefold() != url.casefold()):
        raise Stop("创建后未能核实私有属性或仓库地址，已停止推送")


def list_projects():
    rows = json.loads(gh("repo", "list", "lidefender", "--limit", "1000",
                        "--json", "nameWithOwner,defaultBranchRef,isEmpty,isArchived"))
    choices = {}
    for row in rows:
        name = row["nameWithOwner"]
        branch = (row.get("defaultBranchRef") or {}).get("name")
        if (name.lower().startswith("lidefender/") and name.lower() != "lidefender/code"
                and branch and not row["isEmpty"] and not row["isArchived"]):
            try:
                choices[name.split("/", 1)[1]] = (private_url(name), branch)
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
