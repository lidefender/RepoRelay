"""项目初始化和相对路径匹配对话框。"""
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QAbstractItemView, QFileDialog, QHeaderView,
                               QTableWidget, QTableWidgetItem, QComboBox, QDialog, QHBoxLayout, QLabel, QLineEdit,
                               QPushButton, QVBoxLayout)

import github_projects
from accounts import DEFAULT
from relay import Stop


def dialog(parent, title, hint):
    dlg = QDialog(parent)
    dlg.setWindowTitle(title)
    dlg.setMinimumWidth(610)
    layout = QVBoxLayout(dlg)
    layout.setContentsMargins(22, 22, 22, 22)
    layout.setSpacing(12)
    heading = QLabel(title)
    heading.setObjectName("title")
    layout.addWidget(heading)
    info = QLabel(hint)
    info.setTextFormat(Qt.PlainText)
    info.setWordWrap(True)
    layout.addWidget(info)
    return dlg, layout


def actions(dlg, layout, title):
    buttons = QHBoxLayout()
    buttons.addStretch()
    for text, callback in [("取消", dlg.reject), (title, dlg.accept)]:
        btn = QPushButton(text)
        if callback == dlg.accept:
            btn.setObjectName("primary")
        else:
            btn.setDefault(True)
        btn.clicked.connect(callback)
        buttons.addWidget(btn)
    layout.addLayout(buttons)
    return btn


def setup(parent, path, default_mode=0):
    title = "绑定账号并发布项目" if default_mode else "项目文件夹独立建仓"
    hint = (f"{path}\n\n选择目标 GitHub 账号与仓库可见性（私有或公开），或关联已有远端地址。确认预览后才会创建远端仓库并推送。"
            if default_mode else
            f"{path}\n\n下一步会在原目录初始化 main 或沿用已有仓库，并将父仓已忽略的内部文件记入本地排除规则。取消后续预览会保留这些本地设置。")
    dlg, layout = dialog(parent, title, hint)
    mode = QComboBox()
    mode.addItems(["关联已有远端", "在 GitHub 创建个人私有仓库", "在 GitHub 创建个人公开仓库"])
    layout.addWidget(mode)
    address = QLineEdit()
    layout.addWidget(address)
    credential = QComboBox()
    credential.addItem("凭证 · 按地址自动匹配", "")
    credential.addItem("默认凭证", DEFAULT)
    for login in parent.accounts.logins:
        credential.addItem(login, login)
    layout.addWidget(credential)
    def owner():
        selected = credential.currentData()
        if selected and selected != DEFAULT:
            return selected
        return "lidefender" if "lidefender" in parent.accounts.logins else next(iter(parent.accounts.logins), "lidefender")

    def update_owner():
        if mode.currentIndex():
            address.setText(owner() + "/" + (address.text().split("/")[-1] or path.name))
    credential.currentIndexChanged.connect(update_owner)
    note = QLabel()
    note.setWordWrap(True)
    layout.addWidget(note)
    ok = actions(dlg, layout, "预览并发布" if default_mode else "初始化并预览")
    ok.setEnabled(False)
    address.textChanged.connect(lambda text: ok.setEnabled(bool(text.strip())))
    previous = [0]

    def change(index):
        address.setPlaceholderText("所有者/仓库名" if index else "git@github.com:所有者/仓库.git 或 GitHub HTTPS 地址")
        if index:
            repo_name = address.text().split("/")[-1] if previous[0] and address.text().strip() else path.name
            address.setText(owner() + "/" + repo_name)
        else:
            address.setText("")
        previous[0] = index
        if index == 1:
            note.setText("需要 gh 登录对应账号。确认快照后才创建私有仓库，同步按所选账号的 SSH 或 gh 凭证执行。")
        elif index == 2:
            note.setText("需要 gh 登录对应账号。确认快照后才创建公开仓库，所有人可见，同步按所选账号的 SSH 或 gh 凭证执行。")
        else:
            note.setText("已有本地历史会一并推送。已配置远端的项目须填写原地址。")
    mode.currentIndexChanged.connect(change)
    mode.setCurrentIndex(default_mode)
    change(default_mode)
    if dlg.exec():
        visibility = "public" if mode.currentIndex() == 2 else "private"
        return address.text().strip(), mode.currentIndex() > 0, credential.currentData(), visibility


def mapping(parent, choices, error=""):
    dlg, layout = dialog(parent, "匹配 code 子仓库",
        "根仓库为 lidefender/code · main。同名仓库有多个账号时请手动选择。"
        "未选项不导出。保存清单后可用「从清单恢复」按原路径克隆。" + error)
    menus = {}
    names = {}
    ignored = getattr(parent, "ignored", set())
    root = getattr(parent, "root", None)
    for name in choices:
        basename = name.split("/")[-1].casefold()
        names[basename] = name if basename not in names else ""
    for item in github_projects.profile()["children"]:
        rel = item["path"]
        if root is not None and (root / rel) in ignored:
            continue
        row = QHBoxLayout()
        row.addWidget(QLabel(rel), 1)
        menu = QComboBox()
        menu.addItem("暂不导出", "")
        for name in sorted(choices, key=str.casefold):
            menu.addItem(f"{name}  ·  {choices[name][1]}", name)
        menu.setCurrentIndex(menu.findData(names.get(rel.split("/")[-1].casefold(), "")))
        menus[rel] = menu
        row.addWidget(menu, 1)
        layout.addLayout(row)
    actions(dlg, layout, "确认并导出清单")
    if dlg.exec():
        return {rel: menu.currentData() for rel, menu in menus.items()}


def edit_accounts(parent):
    dlg, layout = dialog(parent, "管理 GitHub 凭证",
        "每个账号可配置 SSH 私钥，也可在「账号授权向导」完成 GitHub CLI (gh) 登录后自动记录（gh 登录状态只读，不可手动勾选；双授权默认优先 SSH，可按账号切换）。移除不会删除本地密钥文件。")
    dlg.resize(920, 430)
    table = QTableWidget(0, 5)
    table.setHorizontalHeaderLabels(["GitHub 登录名", "SSH 私钥路径（可选）", "操作", "gh 登录", "双授权偏好"])
    table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
    table.setColumnWidth(0, 150)
    table.setColumnWidth(2, 76)
    table.setColumnWidth(3, 96)
    table.setColumnWidth(4, 140)
    table.verticalHeader().setDefaultSectionSize(44)
    layout.addWidget(table)

    verified_gh = set(parent.accounts.gh)

    def sync_row_state(row_idx):
        login_item = table.item(row_idx, 0)
        key_item = table.item(row_idx, 1)
        gh_item = table.item(row_idx, 3)
        pref_widget = table.cellWidget(row_idx, 4)
        login_norm = (login_item.text() if login_item else "").strip().casefold()
        has_gh = bool(login_norm and login_norm in verified_gh)
        has_ssh = bool((key_item.text() if key_item else "").strip())
        if gh_item is not None:
            gh_item.setText("已授权" if has_gh else "未授权")
            gh_item.setData(Qt.UserRole, has_gh)
        if pref_widget is not None:
            pref_widget.setEnabled(has_gh and has_ssh)

    def add(login="", filename="", use_gh=False, prefer="ssh"):
        row = table.rowCount()
        table.insertRow(row)
        table.setItem(row, 0, QTableWidgetItem(login))
        field = QTableWidgetItem(filename)
        table.setItem(row, 1, field)
        pick = QPushButton("选择")
        def browse():
            chosen = QFileDialog.getOpenFileName(dlg, "选择 SSH 私钥", str(Path.home() / ".ssh"))[0]
            if chosen:
                field.setText(chosen)
        pick.clicked.connect(browse)
        table.setCellWidget(row, 2, pick)
        gh_item = QTableWidgetItem("已授权" if use_gh else "未授权")
        gh_item.setData(Qt.UserRole, bool(use_gh))
        gh_item.setTextAlignment(Qt.AlignCenter)
        gh_item.setFlags(gh_item.flags() & ~Qt.ItemIsEditable)
        table.setItem(row, 3, gh_item)
        pref_box = QComboBox()
        pref_box.addItem("优先 SSH", "ssh")
        pref_box.addItem("优先 gh (HTTPS)", "gh")
        pref_box.setCurrentIndex(1 if prefer == "gh" else 0)
        pref_box.setEnabled(bool(use_gh and filename.strip()))
        table.setCellWidget(row, 4, pref_box)
        table.setCurrentCell(row, 0)

    for login in parent.accounts.logins:
        add(
            login,
            parent.accounts.keys.get(login, ""),
            login in parent.accounts.gh,
            parent.accounts.prefer.get(login, "ssh"),
        )
    if not table.rowCount():
        add()
    table.cellChanged.connect(lambda r, c: sync_row_state(r) if c in (0, 1) else None)
    tools = QHBoxLayout()
    create = QPushButton("添加账号")
    create.clicked.connect(lambda: add())
    remove = QPushButton("移除选中行")
    remove.clicked.connect(lambda: table.removeRow(table.currentRow()))
    tools.addWidget(create)
    tools.addWidget(remove)
    tools.addStretch()
    layout.addLayout(tools)
    actions(dlg, layout, "保存凭证")
    while dlg.exec():
        try:
            rows = []
            for i in range(table.rowCount()):
                login_text = table.item(i, 0).text() if table.item(i, 0) else ""
                key_text = table.item(i, 1).text() if table.item(i, 1) else ""
                login_norm = login_text.strip().casefold()
                use_gh = bool(login_norm and login_norm in verified_gh)
                pref_widget = table.cellWidget(i, 4)
                pref = pref_widget.currentData() if pref_widget else "ssh"
                rows.append((login_text, key_text, use_gh, pref))
            parent.accounts.replace(rows)
            return True
        except Stop as exc:
            parent.warn(exc)
    return False


def account_menu(accounts, path, url):
    menu = QComboBox()
    for text, value in accounts.options(path, url):
        menu.addItem(text, value)
    menu.setCurrentIndex(menu.findData(accounts.selected(path, url)))
    return menu


def restore_choices(parent, entries):
    dlg, layout = dialog(parent, "恢复缺失的仓库",
        f"目标目录为 {parent.root}。请核对每个远端与凭证，已有匹配仓库不会被覆盖。")
    dlg.resize(900, 500)
    table = QTableWidget(len(entries), 3)
    table.setEditTriggers(QAbstractItemView.NoEditTriggers)
    table.setHorizontalHeaderLabels(["相对目录", "远端地址与分支", "凭证"])
    table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
    table.setColumnWidth(0, 180)
    table.setColumnWidth(2, 190)
    table.verticalHeader().setDefaultSectionSize(38)
    menus = {}
    for i, item in enumerate(entries):
        rel, url = item["path"], item["url"]
        for col, text in enumerate([rel, f"{url}  [{item['branch']}]"]):
            cell = QTableWidgetItem(text)
            cell.setToolTip(text)
            table.setItem(i, col, cell)
        menu = account_menu(parent.accounts, parent.root / rel, url)
        menus[rel] = menu
        table.setCellWidget(i, 2, menu)
    layout.addWidget(table)
    actions(dlg, layout, "开始克隆")
    if dlg.exec():
        return {rel: menu.currentData() for rel, menu in menus.items()}


def catalog_choices(parent, entries, *, single=False, return_targets=False):
    has_external = any(e.location == "external" for e in entries)
    extra_hint = "标有「外部」的项目可选遵循相对位置或手动指定本地目录。" if has_external else ""
    dlg, layout = dialog(parent, "恢复缺失仓库",
        f"工作目录  {parent.root}\n勾选要克隆的仓库，使用远端默认分支。标有「同级」的目录会放在工作目录外。{extra_hint}")
    dlg.resize(1120 if has_external else 1010, 600)
    if any(e.location == "sibling" for e in entries):
        outside = QLabel(f"同级目录  {next(e.target(parent.root) for e in entries if e.location == 'sibling')}")
        outside.setTextFormat(Qt.PlainText)
        outside.setWordWrap(True)
        layout.addWidget(outside)
    cols = ["目标目录", "本地位置", "GitHub 仓库", "本机凭证"] if has_external else ["目标目录", "GitHub 仓库", "本机凭证"]
    table = QTableWidget(len(entries), len(cols))
    table.setEditTriggers(QAbstractItemView.NoEditTriggers)
    table.setHorizontalHeaderLabels(cols)
    table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
    if has_external:
        table.setColumnWidth(1, 240)
        table.setColumnWidth(2, 300)
        table.setColumnWidth(3, 190)
    else:
        table.setColumnWidth(1, 345)
        table.setColumnWidth(2, 210)
    table.verticalHeader().setDefaultSectionSize(38)
    menus = {}
    target_map = {}
    repo_col = 2 if has_external else 1
    cred_col = 3 if has_external else 2

    def display_name(entry, path):
        if path is not None:
            return parent.name(path)
        return f"外部 / {entry.name}（未指定位置）"

    for i, entry in enumerate(entries):
        path = entry.target(parent.root)
        target_map[entry] = path
        name = display_name(entry, path)
        cell = QTableWidgetItem(name)
        cell.setToolTip(str(path) if path is not None else "请点击「本地位置」选择存放目录")
        default_checked = single or (entry.location != "sibling" and path is not None)
        cell.setCheckState(Qt.Checked if default_checked else Qt.Unchecked)
        table.setItem(i, 0, cell)
        if has_external:
            if entry.location == "external":
                loc_menu = QComboBox()
                if entry.relative:
                    loc_menu.addItem(f"遵循相对位置 ({entry.relative})", "relative")
                    loc_menu.addItem("手动指定位置…", "manual")
                else:
                    loc_menu.addItem("手动指定位置…", "manual")

                def bind_location(box=loc_menu, e=entry, item_cell=cell):
                    def on_activated(idx):
                        if box.itemData(idx) == "relative":
                            rel_target = e.target(parent.root)
                            target_map[e] = rel_target
                            item_cell.setText(display_name(e, rel_target))
                            item_cell.setToolTip(str(rel_target))
                            return
                        raw = QFileDialog.getExistingDirectory(
                            dlg, f"选择 {e.slug} 的本地存放目录", str(parent.root.parent),
                            QFileDialog.ShowDirsOnly | QFileDialog.DontResolveSymlinks)
                        if not raw:
                            if e.relative:
                                box.blockSignals(True)
                                box.setCurrentIndex(0)
                                box.blockSignals(False)
                                rel_target = e.target(parent.root)
                                target_map[e] = rel_target
                                item_cell.setText(display_name(e, rel_target))
                                item_cell.setToolTip(str(rel_target))
                            return
                        picked = Path(raw).resolve()
                        if picked == parent.root or parent.root.is_relative_to(picked):
                            parent.warn("不能选择工作目录或其上级目录")
                            if e.relative and target_map[e] == e.target(parent.root):
                                box.blockSignals(True)
                                box.setCurrentIndex(0)
                                box.blockSignals(False)
                            return
                        target_map[e] = picked
                        box.setItemText(idx, f"手动：{picked}")
                        box.setToolTip(str(picked))
                        item_cell.setText(display_name(e, picked))
                        item_cell.setToolTip(str(picked))
                        item_cell.setCheckState(Qt.Checked)
                        update()
                    box.activated.connect(on_activated)

                bind_location()
                table.setCellWidget(i, 1, loc_menu)
            else:
                loc_item = QTableWidgetItem("工作目录同级" if entry.location == "sibling" else "工作目录内")
                loc_item.setToolTip(str(path) if path else "")
                table.setItem(i, 1, loc_item)
        remote = QTableWidgetItem(entry.slug)
        remote.setToolTip(entry.url)
        table.setItem(i, repo_col, remote)
        menu = account_menu(parent.accounts, path or parent.root, entry.url)
        menus[entry] = menu
        table.setCellWidget(i, cred_col, menu)
    layout.addWidget(table)
    controls = QHBoxLayout()
    selected = QLabel()
    for title, check in [("全选", Qt.Checked), ("清空", Qt.Unchecked)]:
        btn = QPushButton(title)
        def mark(checked=False, state=check):
            for row in range(table.rowCount()):
                table.item(row, 0).setCheckState(state)
        btn.clicked.connect(mark)
        controls.addWidget(btn)
    controls.addWidget(selected)
    controls.addStretch()
    layout.addLayout(controls)
    start = actions(dlg, layout, "开始克隆")

    def choices():
        return {entry: menus[entry].currentData() for i, entry in enumerate(entries)
                if table.item(i, 0).checkState() == Qt.Checked}

    def update():
        n = len(choices())
        start.setEnabled(bool(n))
        selected.setText(f"已选 {n} / {len(entries)}")
    table.itemChanged.connect(update)
    update()
    while dlg.exec():
        picked_keys = choices()
        missing_loc = [e for e in picked_keys if target_map.get(e) is None]
        if missing_loc:
            parent.warn(f"请先为 {missing_loc[0].slug} 手动指定本地存放目录")
            continue
        if return_targets:
            picked_targets = {e: target_map[e] for e in picked_keys}
            return picked_keys, picked_targets
        return picked_keys


def ignored_projects(parent, paths):
    dlg, layout = dialog(parent, "已忽略项目",
        "只对本机当前工作目录生效。勾选后恢复到主列表，不会克隆、提交或推送。")
    dlg.resize(760, 470)
    table = QTableWidget(len(paths), 2)
    table.setEditTriggers(QAbstractItemView.NoEditTriggers)
    table.setHorizontalHeaderLabels(["项目", "本机路径"])
    table.setColumnWidth(0, 235)
    table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
    table.verticalHeader().setVisible(False)
    for i, path in enumerate(paths):
        item = QTableWidgetItem(parent.name(path))
        item.setCheckState(Qt.Unchecked)
        table.setItem(i, 0, item)
        location = QTableWidgetItem(str(path))
        location.setToolTip(str(path))
        table.setItem(i, 1, location)
    layout.addWidget(table)
    restore = actions(dlg, layout, "恢复显示")
    restore.setEnabled(False)

    def checked():
        return {p for i, p in enumerate(paths) if table.item(i, 0).checkState() == Qt.Checked}
    table.itemChanged.connect(lambda: restore.setEnabled(bool(checked())))
    return checked() if dlg.exec() else set()
