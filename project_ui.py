"""项目初始化和相对路径匹配对话框。"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QComboBox, QDialog, QHBoxLayout, QLabel, QLineEdit,
                               QPushButton, QVBoxLayout)

import github_projects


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


def setup(parent, path):
    dlg, layout = dialog(parent, "项目文件夹独立建仓",
        f"{path}\n\n下一步会在原目录初始化 main 或沿用已有仓库，并将父仓已忽略的内部文件记入本地排除规则。取消后续预览会保留这些本地设置。")
    mode = QComboBox()
    mode.addItems(["关联已有远端", "在 GitHub 创建个人私有仓库"])
    layout.addWidget(mode)
    address = QLineEdit()
    layout.addWidget(address)
    note = QLabel()
    note.setWordWrap(True)
    layout.addWidget(note)
    ok = actions(dlg, layout, "初始化并预览")
    ok.setEnabled(False)
    address.textChanged.connect(lambda text: ok.setEnabled(bool(text.strip())))

    def change(index):
        address.setPlaceholderText("所有者/仓库名" if index else "git@github.com:所有者/仓库.git 或 GitHub HTTPS 地址")
        address.setText("lidefender/" + path.name if index else "")
        note.setText("需要 gh auth login 登录对应账号。确认快照后才创建私有仓库，推送使用 SSH。"
                     if index else "已有本地历史会一并推送。已配置远端的项目须填写原地址。")
    mode.currentIndexChanged.connect(change)
    change(0)
    if dlg.exec():
        return address.text().strip(), bool(mode.currentIndex())


def mapping(parent, choices, error=""):
    dlg, layout = dialog(parent, "匹配 code 子仓库",
        "根仓库为 lidefender/code · main。请确认同名建议，名称不同可从列表改选。"
        "未选项不导出。保存清单后可用「从清单恢复」按原路径克隆。" + error)
    menus = {}
    names = {n.casefold(): n for n in choices}
    for item in github_projects.profile()["children"]:
        rel = item["path"]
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
