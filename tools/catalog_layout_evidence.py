"""目录显示区排版离屏证据脚本：构造隔离工作区，渲染截图与布局几何 JSON。

用法示例：
  QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python tools/catalog_layout_evidence.py \
      --width 1366 --height 768 --out evidence/catalog-layout/after-1366x768.png \
      --json evidence/catalog-layout/after-1366x768.json
高 DPI 场景在启动前设置 `QT_SCALE_FACTOR=2` 或 `1.5`；脚本记录逻辑尺寸、DPR 与物理像素。
"""
import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QPushButton

import app
from relay import run

LONG_FOLDERS = (
    "前端项目组-客户管理系统-新代版本-2026年度重构",
    "后端服务组-数据同步与对账平台-内部资料",
    "移动端应用组-安卓与苹果双端发布仓库-长期维护",
    "硬件驱动与固件升级工具-测试验证资料目录",
    "人工智能模型推理服务-本地部署与评测脚本集合",
    "文档归档-产品需求说明书与交付验收材料汇总",
)

# 最坏场景：6 个连续超长中文目录，在 1366 列宽下自然换行 3+ 行、800 列宽下 5+ 行。
WORST_FOLDERS = (
    "前端项目组-客户管理系统-新代版本-2026年度重构-移动端与桌面端联合交付验收归档资料完整目录-华东华东华南分公司",
    "后端服务组-数据同步与对账平台-内部资料-跨区域多租户迁移演练与回归验证记录长期保存汇总目录-第一至第四季度",
    "移动端应用组-安卓与苹果双端发布仓库-长期维护-应用商店审核合规材料与版本发布记录归档目录-全量历史版本",
    "硬件驱动与固件升级工具-测试验证资料目录-产线烧录批量校准记录与现场问题跟踪文档完整汇总-含签名与校验记录",
    "人工智能模型推理服务-本地部署与评测脚本集合-模型权重校验与性能对比实验报告长期归档目录-多硬件平台结果",
    "文档归档-产品需求说明书与交付验收材料汇总-跨年度版本变更审批单与客户签字确认扫描件目录-最终归档版本",
)


def _init_repo(path, *, branch="main", file_name="a.txt"):
    run(path, "init", "-b", branch)
    run(path, "config", "user.name", "测试")
    run(path, "config", "user.email", "gui@example.invalid")
    (path / file_name).write_text("x", encoding="utf-8")
    run(path, "add", file_name)
    run(path, "commit", "-m", "init")


def build_workspace(base: Path, *, worst_case=False):
    root = base / "代码工作区"
    root.mkdir(parents=True)
    run(root, "init", "-b", "main")
    run(root, "config", "user.name", "测试")
    run(root, "config", "user.email", "gui@example.invalid")
    run(root, "remote", "add", "origin", "ssh://git@github.com/lidefender/code.git")
    if not worst_case:
        (root / ".gitignore").write_text("/归档资料/\n", encoding="utf-8")
    (root / "README.md").write_text("workspace", encoding="utf-8")
    run(root, "add", "README.md", *([] if worst_case else [".gitignore"]))
    run(root, "commit", "-m", "基础")
    if not worst_case:
        for name in ("客户订单同步服务", "本地数据归档工具"):
            path = root / name
            path.mkdir()
            _init_repo(path)
        long_repo = root / "业务线" / "门店库存盘点系统-华东区域-2026年度升级迁移项目"
        long_repo.mkdir(parents=True)
        _init_repo(long_repo, file_name="b.txt")
        for name in LONG_FOLDERS:
            folder = root / name
            folder.mkdir()
            (folder / "占位.txt").write_text("x", encoding="utf-8")
        (root / "归档资料").mkdir()
        (root / "归档资料" / "历史说明.txt").write_text("x", encoding="utf-8")
        return root, long_repo
    long_repo = (root / "业务线" /
                 "门店库存盘点系统-华东区域-2026年度升级迁移项目-客户现场实施与验收资料归档-最终交付版")
    long_repo.mkdir(parents=True)
    (root / "业务线" / ".keep").write_text("x", encoding="utf-8")
    run(root, "add", "业务线/.keep")
    run(root, "commit", "-m", "业务线")
    _init_repo(long_repo, file_name="b.txt")
    child_repo = root / "客户订单同步服务-华东区域-2026年度升级迁移项目-客户现场实施与验收资料归档"
    child_repo.mkdir()
    _init_repo(child_repo)
    for name in WORST_FOLDERS:
        folder = root / name
        folder.mkdir()
        (folder / "占位.txt").write_text("x", encoding="utf-8")
    return root, long_repo


def make_results_batch(root):
    specs = (
        ("失败仓库-门店库存盘点系统",
         "远端拒绝推送：权限不足或分支保护，需要核对账号与分支",
         "检查账号权限后重新预览并推送",
         "git push 输出：rejected non-fast-forward\n请手工处理后再试",
         app.STAGE_EXECUTE, True, False),
        ("失败仓库-数据同步平台",
         "预览阶段发现工作区存在未保存改动，无法生成合规快照",
         "先保存快照或提交后再进行同步预览",
         "变更文件列表：README.md、app.py；详情可展开查看",
         app.STAGE_PREVIEW, False, True),
        ("失败仓库-移动端发布",
         "远端持续更新导致推送冲突，需要重新拉取核对",
         "重新预览并确认后再推送，不会覆盖远端",
         "远端分支已更新；历史提交与本地提交分叉",
         app.STAGE_EXECUTE, True, False),
    )
    items = []
    for index, (name, reason, suggestion, detail, stage, execution_failed, preview_failed) in enumerate(specs):
        items.append(app.RepoResult(
            path=root / f"result-failed-{index}", name=name, mode="push",
            operation="预览并推送", stage=stage, category=app.RESULT_FAILED,
            reason=reason, suggestion=suggestion, detail=detail,
            preview_failed=preview_failed, execution_failed=execution_failed))
    return app.BatchResult(operation="预览并推送", mode="push", status="completed",
                           items=items, root=root)


def result_tree_geometry(win):
    center = win.result_center
    tree = center.tree
    tree.doItemsLayout()
    viewport = tree.viewport()
    rows = []
    for index in range(tree.topLevelItemCount()):
        item = tree.topLevelItem(index)
        rect = tree.visualItemRect(item)
        result = item.data(0, Qt.UserRole)
        child = item.child(0)
        widget = tree.itemWidget(item, 5)
        button = None
        if widget is not None:
            point = widget.mapTo(viewport, widget.rect().topLeft())
            button = {
                "text": widget.text(),
                "rect": [point.x(), point.y(), widget.width(), widget.height()],
                "visible": widget.isVisible(),
                "enabled": widget.isEnabled(),
                "inside_viewport": (point.x() >= 0 and point.y() >= 0
                                    and point.x() + widget.width() <= viewport.width()
                                    and point.y() + widget.height() <= viewport.height()),
            }
        child_rect = None
        if child is not None:
            crect = tree.visualItemRect(child)
            child_rect = [crect.x(), crect.y(), crect.width(), crect.height()]
        rows.append({
            "index": index,
            "name": item.text(0),
            "category": item.text(1),
            "path": str(result.path) if result is not None else None,
            "rect": [rect.x(), rect.y(), rect.width(), rect.height()],
            "fully_visible": rect.top() >= 0 and rect.bottom() < viewport.height(),
            "expanded": item.isExpanded(),
            "child_rect": child_rect,
            "retry_button": button,
        })
    return {
        "height": tree.height(),
        "minimum_height": tree.minimumHeight(),
        "maximum_height": tree.maximumHeight(),
        "header_height": tree.header().height(),
        "viewport": [viewport.width(), viewport.height()],
        "horizontal_scrollbar": [tree.horizontalScrollBar().isVisible(),
                                 tree.horizontalScrollBar().height(),
                                 tree.horizontalScrollBar().sizeHint().height()],
        "vertical_scrollbar": [tree.verticalScrollBar().isVisible(),
                               tree.verticalScrollBar().height()],
        "column_widths": [tree.columnWidth(col) for col in range(tree.columnCount())],
        "required_height": center.tree_required_height(),
        "top_level_rows": rows,
        "rows_fully_visible": sum(1 for row in rows if row["fully_visible"]),
    }


def visible_rows(table, gui):
    table.scrollToTop()
    gui.processEvents()
    height = table.viewport().height()
    rows = []
    for row in range(table.rowCount()):
        item = table.item(row, 0)
        if item is None:
            continue
        rect = table.visualItemRect(item)
        if rect.top() >= 0 and rect.bottom() < height:
            rows.append({"row": row, "text": item.text(), "top": rect.top(), "height": rect.height()})
    return rows


def geometry(widget, window):
    point = widget.mapTo(window, widget.rect().topLeft())
    return [point.x(), point.y(), widget.width(), widget.height()]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--width", type=int, default=1366)
    parser.add_argument("--height", type=int, default=768)
    parser.add_argument("--out", required=True)
    parser.add_argument("--json", default="")
    parser.add_argument("--with-catalog", action="store_true")
    parser.add_argument("--seed-layout", default="", help="预置 catalog_layout_v1 JSON")
    parser.add_argument("--seed-legacy-key", default="")
    parser.add_argument("--seed-legacy-value", default="")
    parser.add_argument("--worst-case", action="store_true",
                        help="使用 6 个连续超长中文路径的最坏数据集")
    parser.add_argument("--with-results", action="store_true",
                        help="注入真实失败结果批次，记录结果树首行/重试按钮/详情几何")
    args = parser.parse_args()

    gui = QApplication.instance() or QApplication([])
    gui.setStyle("Fusion")
    gui.setStyleSheet(app.CSS)
    tmp = tempfile.TemporaryDirectory()
    base = Path(tmp.name).resolve()
    root, long_repo = build_workspace(base, worst_case=args.worst_case)
    if args.with_catalog:
        (root / "github-仓库地址.json").write_text(json.dumps({
            "alice": {"repositories": {
                "missing-one": "https://github.com/alice/missing-one",
                "missing-two": "https://github.com/alice/missing-two",
            }}
        }, ensure_ascii=False), encoding="utf-8")
    settings_path = base / "ui.ini"
    settings = QSettings(str(settings_path), QSettings.IniFormat)
    if args.seed_layout:
        settings.setValue("catalog_layout_v1", args.seed_layout)
    if args.seed_legacy_key:
        settings.setValue(args.seed_legacy_key, args.seed_legacy_value)
    settings.sync()
    win = app.Window(str(root), settings, check_updates=False, device_store_dir=base / "device",
                     plan_path=base / "scheduled.json", scheduled_tick_ms=0)
    win.resize(args.width, args.height)
    win.show()
    deadline = time.monotonic() + 60
    while win.worker is not None and time.monotonic() < deadline:
        gui.processEvents()
        time.sleep(.01)
    for _ in range(40):
        gui.processEvents()
        time.sleep(.01)
    if args.with_results:
        win._publish_batch_result(make_results_batch(root))
        for _ in range(40):
            gui.processEvents()
            time.sleep(.01)
    table = win.table
    rows = visible_rows(table, gui)
    image = win.grab()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    image.save(str(out))
    physical = QImage(str(out)).size()
    splitter = getattr(win, "catalog_splitter", None)
    data = {
        "window_logical": [win.width(), win.height()],
        "device_pixel_ratio": win.devicePixelRatioF(),
        "image_physical_px": [physical.width(), physical.height()],
        "table_geo": geometry(table, win),
        "table_viewport_height": table.viewport().height(),
        "table_rows": table.rowCount(),
        "table_row_heights": [table.rowHeight(r) for r in range(table.rowCount())],
        "table_column_widths": [table.columnWidth(c) for c in range(table.columnCount())],
        "table_horizontal_scrollbar": table.horizontalScrollBar().isVisible(),
        "visible_complete_rows_count": len(rows),
        "visible_complete_rows": rows,
        "long_path_row_height": next((table.rowHeight(r) for r in range(table.rowCount())
                                      if "华东区域" in (table.item(r, 0).text() if table.item(r, 0) else "")), None),
        "max_row_height": max((table.rowHeight(r) for r in range(table.rowCount())), default=None),
        "long_path_tooltip": next((table.item(r, 0).toolTip() for r in range(table.rowCount())
                                   if table.item(r, 0) and "华东区域" in table.item(r, 0).text()), None),
        "worst_case": bool(args.worst_case),
        "splitter_geo": geometry(splitter, win) if splitter is not None else None,
        "splitter_sizes": splitter.sizes() if splitter is not None else None,
        "splitter_handle_width": splitter.handleWidth() if splitter is not None else None,
        "controls_height": win.controls.height(),
        "catalog_bar_visible": win.catalog_bar.isVisible(),
        "result_center_geo": geometry(win.result_center, win),
        "result_tree_geo": geometry(win.result_center.tree, win),
        "result_tree": result_tree_geometry(win),
        "details_geo": geometry(win.details, win),
        "buttons": {
            name: geometry(getattr(win, name), win)
            for name in ("snapshot_button", "edit_rules_button", "rules_button",
                         "sync_button", "sync_menu_button", "ignored_button", "manage")
        },
        "controls_buttons_visible_and_inside": all(
            widget.mapTo(win, widget.rect().topLeft()).x() >= 0
            and widget.mapTo(win, widget.rect().topLeft()).y() >= 0
            and widget.mapTo(win, widget.rect().topLeft()).x() + widget.width() <= win.width()
            and widget.mapTo(win, widget.rect().topLeft()).y() + widget.height() <= win.height()
            for widget in win.controls.findChildren(QPushButton) if widget.isVisible()
        ),
        "controls_buttons_visible": [
            widget.text() for widget in win.controls.findChildren(QPushButton) if widget.isVisible()
        ],
        "row_texts": [table.item(r, 0).text() if table.item(r, 0) else None
                      for r in range(table.rowCount())],
        "long_repo": str(long_repo),
        "saved_layout": getattr(win, "_catalog_saved_layout", None),
        "catalog_layout_setting": settings.value("catalog_layout_v1"),
    }
    if args.json:
        json_path = Path(args.json)
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(data, ensure_ascii=False, indent=2))
    win.close()
    tmp.cleanup()


if __name__ == "__main__":
    main()
