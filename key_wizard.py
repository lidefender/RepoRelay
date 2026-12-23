"""GitHub 账号授权向导：同时支持 SSH 密钥与 GitHub CLI (gh) 登录。"""
from pathlib import Path

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QApplication, QComboBox, QDialog, QHBoxLayout, QLabel,
                               QLineEdit, QPushButton, QTabWidget, QTextEdit,
                               QVBoxLayout, QWidget)

import github_projects
import ssh_setup
from relay import Stop


class KeyWizard(QDialog):
    _gh_code_ready = Signal(str, str)

    def __init__(self, parent, worker_class):
        super().__init__(parent)
        self.accounts = parent.accounts
        self.worker_class = worker_class
        self.worker = None
        self._active_proc = None
        self.cancelled = False
        self.saved = False
        self.private = None
        self._gh_device_url = github_projects.DEVICE_URL
        self.setWindowTitle("GitHub 账号授权向导")
        self.resize(760, 660)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(12)

        def make_label(text, style="", target=layout):
            widget = QLabel(text)
            widget.setTextFormat(Qt.PlainText)
            widget.setWordWrap(True)
            widget.setObjectName(style)
            target.addWidget(widget)
            return widget

        def make_button(text, callback, row):
            widget = QPushButton(text)
            widget.setAutoDefault(False)
            widget.clicked.connect(callback)
            row.addWidget(widget)
            return widget

        make_label("GitHub 账号授权向导", "title")
        make_label(
            "多电脑同步可任选 SSH 密钥或 GitHub CLI (gh) 登录，同一账号也可同时配置两种方式（默认优先 SSH，可在「管理账号」切换）。",
            "hint",
        )

        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)

        # ---- Tab 1: SSH 密钥 ----
        ssh_page = QWidget()
        ssh_layout = QVBoxLayout(ssh_page)
        ssh_layout.setContentsMargins(14, 14, 14, 14)
        ssh_layout.setSpacing(10)

        make_label("1  ·  填写 GitHub 登录名，或选择已有账号复测", target=ssh_layout)
        top = QHBoxLayout()
        ssh_layout.addLayout(top)
        self.login = QComboBox()
        self.login.setEditable(True)
        self.login.addItems(sorted(self.accounts.logins))
        self.login.setInsertPolicy(QComboBox.NoInsert)
        self.login.setCurrentIndex(-1)
        self.login.lineEdit().setPlaceholderText("GitHub 用户名，例如 lidefender")
        self.login.setMinimumHeight(36)
        top.addWidget(self.login, 1)
        self.create = make_button("一键创建并打开 GitHub", self.generate, top)
        self.create.setObjectName("primary")
        make_label(
            "新密钥为无口令 Ed25519，保存在本机 ~/.ssh 下。仅复制公钥。需要口令保护时，请在「管理账号」导入已有加密私钥。",
            "hint",
            target=ssh_layout,
        )

        make_label("2  ·  在 GitHub 添加公钥", target=ssh_layout)
        make_label(
            "确认浏览器已登录目标账号，填写标题，选择 Authentication Key，将公钥粘贴到 Key 后点击 Add SSH key。",
            "hint",
            target=ssh_layout,
        )
        self.public = QTextEdit()
        self.public.setReadOnly(True)
        self.public.setPlaceholderText("创建后这里会显示公钥。关闭向导后，再次输入同一账号可继续配置。")
        self.public.setFixedHeight(87)
        ssh_layout.addWidget(self.public)
        middle = QHBoxLayout()
        ssh_layout.addLayout(middle)
        self.copy = make_button("复制公钥", self.copy_public, middle)
        self.open = make_button("打开 GitHub 添加页", self.open_page, middle)
        middle.addStretch()

        make_label("3  ·  添加完成后，检测 SSH 登录并保存账号", target=ssh_layout)
        ssh_actions = QHBoxLayout()
        ssh_layout.addLayout(ssh_actions)
        ssh_actions.addStretch()
        self.check = make_button("检测配置", self.verify, ssh_actions)
        self.check.setObjectName("primary")
        ssh_layout.addStretch()
        self.tabs.addTab(ssh_page, "SSH 密钥")

        # ---- Tab 2: GitHub CLI (gh) 登录 ----
        gh_page = QWidget()
        gh_layout = QVBoxLayout(gh_page)
        gh_layout.setContentsMargins(14, 14, 14, 14)
        gh_layout.setSpacing(10)

        make_label("1  ·  检测或安装 GitHub CLI (gh)", target=gh_layout)
        self.gh_env_label = make_label("", "hint", target=gh_layout)
        gh_env_row = QHBoxLayout()
        gh_layout.addLayout(gh_env_row)
        self.gh_install_btn = make_button("一键安装 GitHub CLI (gh)", self.install_gh, gh_env_row)
        self.gh_install_btn.setObjectName("primary")
        self.gh_site_btn = make_button("打开 gh 官网", self.open_gh_site, gh_env_row)
        gh_env_row.addStretch()

        make_label("2  ·  导入已有登录或网页登录新账号", target=gh_layout)
        make_label(
            "登录成功后会自动将账号记录到 RepoRelay；若该账号已配置 SSH 私钥，两种授权会同时保留，不会互相覆盖。",
            "hint",
            target=gh_layout,
        )
        gh_auth_row = QHBoxLayout()
        gh_layout.addLayout(gh_auth_row)
        self.gh_import_btn = make_button("导入本机已登录的 gh 账号", self.import_gh_accounts, gh_auth_row)
        self.gh_login_btn = make_button("网页登录新的 gh 账号", self.web_login_gh, gh_auth_row)
        self.gh_login_btn.setObjectName("primary")
        gh_auth_row.addStretch()

        make_label("3  ·  一次性设备验证码（网页登录时自动生成）", target=gh_layout)
        code_row = QHBoxLayout()
        gh_layout.addLayout(code_row)
        self.gh_code = QLineEdit()
        self.gh_code.setReadOnly(True)
        self.gh_code.setPlaceholderText("点击「网页登录新的 gh 账号」后在此显示 8 位验证码")
        self.gh_code.setMinimumHeight(36)
        code_row.addWidget(self.gh_code, 1)
        self.gh_copy_code_btn = make_button("复制验证码", self.copy_gh_code, code_row)
        self.gh_open_device_btn = make_button("打开验证页", self.open_gh_device, code_row)
        self.gh_copy_code_btn.setEnabled(False)
        self.gh_open_device_btn.setEnabled(False)
        gh_layout.addStretch()
        self.tabs.addTab(gh_page, "GitHub CLI (gh) 登录")

        # ---- 底部共享状态与关闭 ----
        self.status = make_label("")
        self.status.setMinimumHeight(54)
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        bottom = QHBoxLayout()
        layout.addLayout(bottom)
        bottom.addStretch()
        self.close_button = make_button("关闭", self.reject, bottom)

        self._gh_code_ready.connect(self._on_gh_code)
        self.login.currentTextChanged.connect(self.reset_choice)
        self.reset_choice()
        self.refresh_gh_env()

    def message(self, text, color="#48607c"):
        self.status.setStyleSheet(f"color:{color}")
        self.status.setText(text)

    def _refresh_login_choices(self):
        current = self.login.currentText()
        self.login.blockSignals(True)
        self.login.clear()
        self.login.addItems(sorted(self.accounts.logins))
        self.login.setEditText(current)
        self.login.blockSignals(False)

    def refresh_gh_env(self):
        exe = github_projects.gh_executable()
        if exe:
            self.gh_env_label.setText(f"已检测到 GitHub CLI：{exe}")
            self.gh_install_btn.setVisible(False)
            self.gh_import_btn.setEnabled(True)
            self.gh_login_btn.setEnabled(True)
        else:
            self.gh_env_label.setText("未检测到 GitHub CLI (gh)。可点击下方按钮一键安装，或直接使用「SSH 密钥」标签页。")
            self.gh_install_btn.setVisible(True)
            self.gh_install_btn.setEnabled(True)
            self.gh_import_btn.setEnabled(False)
            self.gh_login_btn.setEnabled(False)

    def reset_choice(self):
        login = self.login.currentText().strip().lower()
        existing = self.accounts.keys.get(login)
        self.private = Path(existing) if existing else None
        self.close_button.setText("关闭")
        self.public.clear()
        self.copy.setEnabled(False)
        self.check.setEnabled(bool(existing))
        self.create.setEnabled(bool(login) and (not existing or self.private == ssh_setup.key_path(login)))
        self.create.setText("复制公钥并打开 GitHub" if existing and self.create.isEnabled()
                            else "一键创建并打开 GitHub")
        self.message(f"将使用已绑定的私钥检测 {login}。如需换钥，请在管理账号中操作。"
                     if existing else "检测成功后才会绑定账号。不会修改其他账号或自动提交 GitHub 表单。")

    def _terminate_active_proc(self):
        proc = self._active_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except OSError:
                    pass

    def reject(self):
        if self.worker:
            self.cancelled = True
            self._terminate_active_proc()
            self.message("已取消，正在等待本机子进程退出，不会保存绑定。")
        else:
            super().reject()

    def closeEvent(self, event):
        if self.worker:
            event.ignore()
            self.reject()
        else:
            super().closeEvent(event)

    def start(self, task, done):
        values = []
        can_generate = self.create.isEnabled()
        self.cancelled = False
        self.worker = self.worker_class(lambda emit: values.append(task()))
        self.login.setEnabled(False)
        self.create.setEnabled(False)
        self.check.setEnabled(False)
        self.gh_install_btn.setEnabled(False)
        self.gh_import_btn.setEnabled(False)
        self.gh_login_btn.setEnabled(False)
        self.close_button.setText("取消")

        def finish():
            error = self.worker.error
            self.worker.deleteLater()
            self.worker = None
            if self.cancelled:
                self.reject()
                return
            self.login.setEnabled(True)
            self.create.setEnabled(can_generate)
            self.check.setEnabled(bool(self.private))
            self.refresh_gh_env()
            self.close_button.setText("关闭")
            try:
                if error:
                    raise error
                done(values[0])
            except (Stop, OSError) as exc:
                self.message(str(exc), "#b42318")

        self.worker.finished.connect(finish)
        self.worker.start()

    # ---- SSH 密钥动作 ----
    def generate(self):
        login = self.login.currentText()
        self.message("正在本机生成或核对密钥…")

        def ready(result):
            self.private, public = result
            self.public.setPlainText(public)
            self.copy.setEnabled(True)
            self.check.setEnabled(True)
            self.create.setText("重新复制并打开 GitHub")
            self.copy_public()
            self.open_page()

        self.start(lambda: ssh_setup.generate(login), ready)

    def copy_public(self):
        text = self.public.toPlainText()
        if text:
            QApplication.clipboard().setText(text)
            self.message("公钥已复制，请在浏览器中确认登录账号为 " + self.login.currentText().strip())

    def open_page(self):
        if not QDesktopServices.openUrl(QUrl(ssh_setup.ADD_KEY_URL)):
            self.message("无法自动打开浏览器，请手动访问 " + ssh_setup.ADD_KEY_URL, "#b42318")

    def verify(self):
        login = self.login.currentText()
        path = self.private
        self.message("正在连接 github.com 并核对账号…")

        def verified(name):
            self.accounts.add_verified(name, path)
            self.saved = True
            self._refresh_login_choices()
            self.message(f"配置成功 · GitHub 已确认账号 {name}，本机已保存该账号的密钥路径。", "#08745e")
            self.close_button.setText("完成")

        self.start(lambda: ssh_setup.verify(login, path), verified)

    # ---- GitHub CLI (gh) 动作 ----
    def open_gh_site(self):
        if not QDesktopServices.openUrl(QUrl(github_projects.GH_INSTALL_URL)):
            self.message("无法自动打开浏览器，请手动访问 " + github_projects.GH_INSTALL_URL, "#b42318")

    def install_gh(self):
        self.message("正在通过系统包管理器安装 GitHub CLI (gh)，请稍候…")

        def installed(exe):
            self.refresh_gh_env()
            self.message(f"安装成功 · 已检测到 {exe}，现在可以点击「网页登录新的 gh 账号」或「导入本机已登录的 gh 账号」。", "#08745e")

        self.start(github_projects.install_gh, installed)

    def import_gh_accounts(self):
        self.message("正在检测本机 gh 已登录的 GitHub 账号…")

        def imported(logins):
            if not logins:
                self.message("未检测到已登录的 github.com 账号，请点击「网页登录新的 gh 账号」。", "#b42318")
                return
            for name in logins:
                self.accounts.add_verified_gh(name)
            self.saved = True
            self._refresh_login_choices()
            self.message(
                f"导入成功 · 已记录 gh 账号：{', '.join(logins)}（原有 SSH 密钥保持不变）。",
                "#08745e",
            )
            self.close_button.setText("完成")

        self.start(github_projects.gh_logged_in_accounts, imported)

    def _on_gh_code(self, code, url):
        self._gh_device_url = url
        self.gh_code.setText(code)
        self.gh_copy_code_btn.setEnabled(True)
        self.gh_open_device_btn.setEnabled(True)
        QApplication.clipboard().setText(code)
        opened = QDesktopServices.openUrl(QUrl(url))
        if opened:
            self.message(f"验证码 {code} 已复制并打开 {url}，请在浏览器粘贴验证码完成授权…")
        else:
            self.message(f"验证码 {code} 已复制，请手动打开浏览器访问 {url} 完成授权…")

    def copy_gh_code(self):
        code = self.gh_code.text().strip()
        if code:
            QApplication.clipboard().setText(code)
            self.message(f"验证码 {code} 已复制到剪贴板，请前往 {self._gh_device_url} 粘贴。")

    def open_gh_device(self):
        if not QDesktopServices.openUrl(QUrl(self._gh_device_url)):
            self.message("无法自动打开浏览器，请手动访问 " + self._gh_device_url, "#b42318")

    def web_login_gh(self):
        self.gh_code.clear()
        self.gh_copy_code_btn.setEnabled(False)
        self.gh_open_device_btn.setEnabled(False)
        self.message("正在启动 gh 网页授权流程，准备获取一次性验证码…")

        def set_proc(proc):
            self._active_proc = proc

        def logged_in(name):
            self.accounts.add_verified_gh(name)
            self.saved = True
            self._refresh_login_choices()
            self.message(
                f"授权成功 · 已通过 gh 登录并记录账号 {name}（可直接在列表同步，也可再为该账号补充 SSH 密钥）。",
                "#08745e",
            )
            self.close_button.setText("完成")

        self.start(
            lambda: github_projects.gh_web_login(
                on_code=lambda code, url: self._gh_code_ready.emit(code, url),
                on_proc=set_proc,
                cancel_check=lambda: self.cancelled,
            ),
            logged_in,
        )
