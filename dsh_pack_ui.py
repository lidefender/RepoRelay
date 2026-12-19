"""RepoRelay · DSH 配置分包与安全同步对话框。"""
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QFileDialog, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPushButton, QTextEdit, QVBoxLayout,
)

import dsh_pack


def _plain(text, obj="hint"):
    lbl = QLabel(text)
    lbl.setTextFormat(Qt.PlainText)
    lbl.setObjectName(obj)
    lbl.setWordWrap(True)
    return lbl


class DshPackDialog(QDialog):
    def __init__(self, parent, worker_cls, *, default_dsh_home=None, default_sync_dir=None):
        super().__init__(parent)
        self.worker_cls = worker_cls
        self.worker = None
        self.last_result = None
        self.setWindowTitle("DSH 配置打包与同步")
        self.resize(820, 650)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(10)
        layout.addWidget(_plain("DSH 配置打包与同步", "title"))
        layout.addWidget(_plain(
            "非密钥配置、技能目录与本地插件源码展开到同步目录（方便 Git diff 与跨设备一键同步）；"
            "带密钥文件单独打成 dsh-secrets-*.zip 并自动写入 .gitignore 阻止上传。"
            "导入时默认保留本机已有密钥文件，插件升级不会覆盖原有密钥。"
        ))

        dsh_default = str(default_dsh_home if default_dsh_home is not None else dsh_pack.resolve_dsh_home())
        sync_default = str(default_sync_dir if default_sync_dir is not None else "")

        self._dsh_edit = QLineEdit(dsh_default)
        self._sync_edit = QLineEdit(sync_default)
        self._sync_edit.setPlaceholderText("选择展开同步目录（例如工作区下的 dsh-config）")
        self._secrets_edit = QLineEdit()
        self._secrets_edit.setPlaceholderText("可选：留空则自动查找同步目录下最新的 dsh-secrets-*.zip")

        self._browse_dsh = QPushButton("选择…")
        self._browse_sync = QPushButton("选择…")
        self._browse_secrets = QPushButton("选择…")
        self._browse_dsh.clicked.connect(lambda: self._pick_dir(self._dsh_edit, "选择 DSH 数据目录"))
        self._browse_sync.clicked.connect(lambda: self._pick_dir(self._sync_edit, "选择同步目录"))
        self._browse_secrets.clicked.connect(self._pick_secrets_zip)

        for label_text, edit, btn in (
            ("DSH 目录：", self._dsh_edit, self._browse_dsh),
            ("同步目录：", self._sync_edit, self._browse_sync),
            ("密钥包：", self._secrets_edit, self._browse_secrets),
        ):
            row = QHBoxLayout()
            lbl = _plain(label_text)
            lbl.setMinimumWidth(78)
            row.addWidget(lbl)
            row.addWidget(edit, 1)
            row.addWidget(btn)
            layout.addLayout(row)

        # 导出选项
        exp_box = QGroupBox("导出 / 打包到同步目录")
        exp_layout = QVBoxLayout(exp_box)
        exp_opts = QHBoxLayout()
        self._exp_models = QCheckBox("含模型配置")
        self._exp_skills = QCheckBox("含技能目录")
        self._exp_plugins = QCheckBox("含本地插件源码")
        self._exp_secrets = QCheckBox("密钥单独打 zip 并加 .gitignore")
        for cb in (self._exp_models, self._exp_skills, self._exp_plugins, self._exp_secrets):
            cb.setChecked(True)
            exp_opts.addWidget(cb)
        exp_opts.addStretch()
        self._export_btn = QPushButton("打包到同步目录")
        self._export_btn.setObjectName("primary")
        self._export_btn.clicked.connect(self._run_export)
        exp_opts.addWidget(self._export_btn)
        exp_layout.addLayout(exp_opts)
        layout.addWidget(exp_box)

        # 导入选项
        imp_box = QGroupBox("从同步目录导入到 DSH（覆盖前自动备份）")
        imp_layout = QVBoxLayout(imp_box)
        imp_row1 = QHBoxLayout()
        self._imp_configs = QCheckBox("恢复配置文件")
        self._imp_models = QCheckBox("恢复模型配置")
        self._imp_skills = QCheckBox("恢复技能目录")
        self._imp_plugins = QCheckBox("恢复本地插件源码")
        for cb in (self._imp_configs, self._imp_models, self._imp_skills, self._imp_plugins):
            cb.setChecked(True)
            imp_row1.addWidget(cb)
        imp_row1.addStretch()
        imp_layout.addLayout(imp_row1)

        imp_row2 = QHBoxLayout()
        self._imp_secrets = QCheckBox("从密钥包补回缺失密钥")
        self._imp_secrets.setChecked(True)
        self._imp_overwrite_secrets = QCheckBox("强制覆盖已有密钥（慎用）")
        self._imp_overwrite_secrets.setChecked(False)
        self._import_btn = QPushButton("导入到 DSH")
        self._import_btn.clicked.connect(self._run_import)
        imp_row2.addWidget(self._imp_secrets)
        imp_row2.addWidget(self._imp_overwrite_secrets)
        imp_row2.addStretch()
        imp_row2.addWidget(self._import_btn)
        imp_layout.addLayout(imp_row2)
        layout.addWidget(imp_box)

        # 联动门控
        self._imp_configs.toggled.connect(self._imp_models.setEnabled)
        self._imp_secrets.toggled.connect(self._on_imp_secrets_toggled)

        # 日志
        self._log = QTextEdit()
        self._log.setReadOnly(True)
        self._log.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self._log.setPlaceholderText("执行日志会显示在这里（不打印任何密钥内容）。")
        layout.addWidget(self._log, 1)

        bottom = QHBoxLayout()
        bottom.addStretch()
        self._close_btn = QPushButton("关闭")
        self._close_btn.clicked.connect(self.reject)
        bottom.addWidget(self._close_btn)
        layout.addLayout(bottom)

    def _on_imp_secrets_toggled(self, checked):
        self._imp_overwrite_secrets.setEnabled(checked)
        if not checked:
            self._imp_overwrite_secrets.setChecked(False)

    def _pick_dir(self, edit, title):
        chosen = QFileDialog.getExistingDirectory(self, title, edit.text().strip() or str(Path.home()))
        if chosen:
            edit.setText(chosen)

    def _pick_secrets_zip(self):
        start = self._sync_edit.text().strip() or str(Path.home())
        chosen = QFileDialog.getOpenFileName(self, "选择密钥压缩包", start, "ZIP (*.zip)")[0]
        if chosen:
            self._secrets_edit.setText(chosen)

    def _append(self, text):
        self._log.append(text)

    def _set_busy(self, busy):
        for w in (
            self._dsh_edit, self._sync_edit, self._secrets_edit,
            self._browse_dsh, self._browse_sync, self._browse_secrets,
            self._exp_models, self._exp_skills, self._exp_plugins, self._exp_secrets,
            self._imp_configs, self._imp_skills, self._imp_plugins,
            self._imp_secrets, self._export_btn, self._import_btn, self._close_btn,
        ):
            w.setEnabled(not busy)
        self._imp_models.setEnabled((not busy) and self._imp_configs.isChecked())
        self._imp_overwrite_secrets.setEnabled((not busy) and self._imp_secrets.isChecked())

    def _start(self, task, on_done):
        if self.worker is not None:
            return
        self._set_busy(True)
        holder = []

        def run_task(_emit):
            holder.append(task())

        worker = self.worker_cls(run_task)
        self.worker = worker

        def finished():
            err = worker.error
            self.worker = None
            worker.deleteLater()
            self._set_busy(False)
            if err is not None:
                self._append(f"操作失败 · {err}")
                QMessageBox.warning(self, "DSH 配置打包与同步", str(err))
                return
            on_done(holder[0])

        worker.finished.connect(finished)
        worker.start()

    def _check_paths(self):
        dsh_text = self._dsh_edit.text().strip()
        sync_text = self._sync_edit.text().strip()
        if not dsh_text:
            QMessageBox.warning(self, "DSH 配置打包与同步", "请先填写 DSH 数据目录")
            return None
        if not sync_text:
            QMessageBox.warning(self, "DSH 配置打包与同步", "请先填写同步目录")
            return None
        return Path(dsh_text), Path(sync_text)

    def _run_export(self):
        paths = self._check_paths()
        if paths is None:
            return
        dsh_home, sync_dir = paths
        opts = dict(
            include_models=self._exp_models.isChecked(),
            include_skills=self._exp_skills.isChecked(),
            include_plugins=self._exp_plugins.isChecked(),
            pack_secrets=self._exp_secrets.isChecked(),
        )
        self._append("开始导出 DSH 配置到同步目录…")

        def done(res: dsh_pack.ExportResult):
            self.last_result = ("export", res)
            self._append(f"导出完成 · 非密钥文件 {res.file_count} 项 · 插件 {len(res.plugin_names)} 个")
            if res.secrets_zip is not None:
                self._append(f"密钥压缩包已生成 · {res.secrets_zip.name}（共 {res.secret_count} 项，已加入 .gitignore 不上传）")
            elif res.secret_count:
                self._append(f"已排除 {res.secret_count} 个密钥文件（未生成压缩包）")
            if res.gitignore_updated:
                self._append("已自动更新同步目录 .gitignore 屏蔽密钥文件")
            for w in res.warnings:
                self._append(f"提示 · {w}")

        self._start(lambda: dsh_pack.export_dsh_config(dsh_home, sync_dir, **opts), done)

    def _run_import(self):
        paths = self._check_paths()
        if paths is None:
            return
        dsh_home, sync_dir = paths
        overwrite_secrets = self._imp_secrets.isChecked() and self._imp_overwrite_secrets.isChecked()
        if overwrite_secrets:
            ans = QMessageBox.warning(
                self, "确认覆盖已有密钥",
                "已勾选「强制覆盖已有密钥」，若目标机存在同名密钥文件，将先备份再被压缩包内容覆盖。确定继续吗？",
                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel,
            )
            if ans != QMessageBox.Yes:
                return
        sec_text = self._secrets_edit.text().strip()
        opts = dict(
            secrets_zip=Path(sec_text) if sec_text else None,
            restore_configs=self._imp_configs.isChecked(),
            restore_models=self._imp_models.isChecked(),
            restore_skills=self._imp_skills.isChecked(),
            restore_plugins=self._imp_plugins.isChecked(),
            restore_secrets=self._imp_secrets.isChecked(),
            overwrite_secrets=overwrite_secrets,
        )
        self._append("开始从同步目录导入 DSH 配置…")

        def done(res: dsh_pack.ImportResult):
            self.last_result = ("import", res)
            self._append(f"导入完成 · 已恢复 {res.restored_count} 项")
            if res.backup_dir is not None:
                self._append(f"覆盖前已备份至 · {res.backup_dir.name}")
            if res.kept_secrets:
                self._append(f"已保留本机现有密钥（未覆盖）· {len(res.kept_secrets)} 项")
            if res.restored_secrets:
                self._append(f"已从密钥包恢复 · {len(res.restored_secrets)} 项")
            if res.plugins_queued:
                self._append(f"已写入待安装插件队列（重启 DSH 自动安装）· {', '.join(res.plugins_queued)}")
            for w in res.warnings:
                self._append(f"提示 · {w}")

        self._start(lambda: dsh_pack.import_dsh_config(sync_dir, dsh_home, **opts), done)

    def closeEvent(self, event):
        if self.worker is not None:
            event.ignore()
            QMessageBox.warning(self, "DSH 配置打包与同步", "任务仍在执行，请等待结束后关闭")
            return
        event.accept()

    def reject(self):
        if self.worker is not None:
            QMessageBox.warning(self, "DSH 配置打包与同步", "任务仍在执行，请等待结束后关闭")
            return
        super().reject()
