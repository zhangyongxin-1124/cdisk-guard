# -*- coding: utf-8 -*-
"""
guard_gui.py — C 盘守卫 · 桌面版 v6.7
======================================
在原有守护引擎之上提供真正的桌面软件体验：

  1. 图形主界面 —— C 盘概况 / 今日新增 / 守卫记录 / 隔离区 / 设置
  2. 关闭（×）不退出 —— 缩到系统托盘，后台继续守护；托盘右键才真正退出
  3. 今日新增监测 —— 今天 C 盘多了什么、来自哪个软件、占多少空间，
     勾选后一键移动到其他盘
  4. 写入询问改版 ——
       【是】  仍然保存到 C 盘
       【否】  弹出二级选择：选其他本地盘 / 浏览文件夹 /
               取消（不安装、不下载、不存储 —— 立即删除刚写入的文件）

原有能力全部保留：聚合监控、删除保护（隔离区）、安装哨兵、空间告警、
周报仪表盘、开机自启、单实例互斥。
"""

import os
import sys
import csv
import json
import re
import time
import shutil
import subprocess
import threading
import datetime
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PySide6.QtCore import (Qt, QTimer, Signal, QObject, QSize, QRectF, QPointF,
                            QDate)
from PySide6.QtGui import QIcon, QAction, QColor, QFont, QPixmap, QPainter, QPen, QFontMetrics
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QLabel, QPushButton, QVBoxLayout,
    QHBoxLayout, QTabWidget, QTreeWidget, QTreeWidgetItem, QComboBox,
    QCheckBox, QSpinBox, QGroupBox, QProgressBar,
    QMessageBox, QDialog, QListWidget, QListWidgetItem, QFileDialog,
    QSystemTrayIcon, QMenu, QHeaderView, QAbstractItemView, QStyle,
    QGridLayout, QLineEdit, QStackedWidget, QFrame, QScrollArea, QSizePolicy,
    QDateEdit, QTableWidget, QTableWidgetItem, QTextEdit, QInputDialog,
    QDoubleSpinBox,
)

from guard_appdir import APP_DIR        # 统一数据目录（自动适配本机）
import guard_fastscan             # v6.12 高性能扫描引擎

# 程序自带的静态资源（图标、声明文件）放在 exe 旁边，不属于"数据"，
# 因此始终按 exe 所在目录找——数据目录可能已回退到 %LOCALAPPDATA%。
EXE_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) \
    else Path(__file__).parent


def _resource(name: str) -> Path:
    """找程序自带资源：先 exe 同目录，找不到再看数据目录。"""
    for base in (EXE_DIR, APP_DIR):
        p = base / name
        if p.exists():
            return p
    return EXE_DIR / name
sys.path.insert(0, str(APP_DIR))

import c_disk_guard as engine
import guard_today
import guard_quarantine
import guard_dashboard
import guard_growth
import guard_drives
import guard_rules
import guard_cleaner
import guard_legacy
import guard_migrate          # v6.14 软件迁移向导
import guard_attribution      # v6.14 来源归因增强
import guard_policy           # v6.14 可选监控盘 + 拦截白名单
import guard_linkdisk         # v6.15 联动盘
import guard_sysclean         # v6.20 系统缓存清理
import guard_theme as GT
from guard_bridge import bridge, IDYES, IDNO, IDCANCEL, IDOK

APP_NAME = "C盘守卫"
APP_VERSION = "6.20"
ICON_PATH = _resource("guard_icon.ico")
MB = engine  # 常量速记

# ============================================================
# Qt 侧弹窗桥（主线程执行）
# ============================================================

_BTN_MAP = {"yesnocancel": (IDYES, IDNO, IDCANCEL),
            "yesno": (IDYES, IDNO),
            "okcancel": (IDOK, IDCANCEL),
            "ok": (IDOK,)}
_BTN_TEXT = {IDYES: "是", IDNO: "否", IDCANCEL: "取消", IDOK: "确定"}
_ICON_MAP = {"info": QMessageBox.Icon.Information,
             "warning": QMessageBox.Icon.Warning,
             "question": QMessageBox.Icon.Question,
             "error": QMessageBox.Icon.Critical}


class BridgeUI(QObject):
    """轮询桥队列，把引擎线程的问答请求 / 自建对话框在主线程执行。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._poll)
        self.timer.start(120)

    def _poll(self):
        # 1) 通用问答 / 对话框请求（对话框由主线程构建，避免跨线程创建 QWidget）
        while True:
            try:
                req = bridge.requests.get_nowait()
            except Exception:
                break
            try:
                if req["kind"] == "ask":
                    req["result"] = self._ask(req["payload"])
                elif req["kind"] == "dialog":
                    req["result"] = self._dialog(req["payload"])
            except Exception:
                req["result"] = None
            req["event"].set()

    def ask_now(self, p: dict) -> int:
        return self._ask(p)

    def _dialog(self, p: dict) -> dict:
        """在主线程构建并执行自建对话框，返回选择结果。"""
        t = p.get("type")
        if t == "ask_write":
            dlg = AskWriteDialog(p["title"], p["text"])
            dlg.exec()
            return {"choice": dlg.result_id}
        if t in ("secondary", "pick_drive"):
            dlg = DrivePickDialog(p["title"], p["hint"])
            dlg.exec()
            return {"action": dlg.choice, "root": dlg.picked_root}
        if t == "root_folder":
            dlg = RootFolderDialog(p["title"], p["text"])
            dlg.exec()
            return {"choice": dlg.result_id}
        if t == "link_disk":
            dlg = LinkDiskDialog(p["title"], p["text"], p.get("app_name", ""))
            dlg.exec()
            return {"action": dlg.action}
        if t == "app_block":
            dlg = BlockedAppDialog(p["title"], p["text"], p.get("rule_name", ""))
            dlg.exec()
            return {"action": dlg.action}
        return {}

    def _ask(self, p: dict) -> int:
        box = QMessageBox()
        box.setWindowTitle(p["title"])
        box.setText(p["text"].replace("\\n", "\n") if "\\n" in p["text"] else p["text"])
        box.setIcon(_ICON_MAP.get(p.get("icon", "info"), QMessageBox.Icon.Information))
        ids = _BTN_MAP.get(p.get("buttons", "ok"), (IDOK,))
        buttons = []
        for bid in ids:
            b = box.addButton(_BTN_TEXT.get(bid, "确定"),
                              QMessageBox.ButtonRole.ActionRole)
            buttons.append((b, bid))
            if p.get("default") == _BTN_TEXT.get(bid, ""):
                box.setDefaultButton(b)
        if not box.defaultButton() and buttons:
            box.setDefaultButton(buttons[-1][0])
        box.exec()
        clicked = box.clickedButton()
        for b, bid in buttons:
            if b is clicked:
                return bid
        return ids[-1]


def qt_alert_box(title, text, style=0, beep=0):
    """替换 engine.alert_box：把原有所有系统弹窗变成 Qt 窗口。"""
    if style & engine.MB_YESNOCANCEL == engine.MB_YESNOCANCEL:
        buttons = "yesnocancel"
    elif style & engine.MB_YESNO == engine.MB_YESNO:
        buttons = "yesno"
    elif style & engine.MB_OKCANCEL == engine.MB_OKCANCEL:
        buttons = "okcancel"
    else:
        buttons = "ok"
    icon = "info"
    if style & engine.MB_ICONWARNING:
        icon = "warning"
    elif style & engine.MB_ICONQUESTION:
        icon = "question"
    elif style & engine.MB_ICONERROR:
        icon = "error"
    r = bridge.ask(title, text, buttons, icon)
    if buttons == "okcancel":
        return IDOK if r == IDOK else IDCANCEL
    return r


# ============================================================
# 二级选择对话框
# ============================================================

class AskWriteDialog(QDialog):
    """写入询问（改版）：是 = 仍保存C盘；否 = 进入二级选择。"""

    def __init__(self, title, text, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.resize(560, 420)
        self.result_id = IDCANCEL
        lay = QVBoxLayout(self)
        lbl = QLabel(text)
        lbl.setWordWrap(True)
        lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lbl.setStyleSheet("font-size:13px; line-height:150%;")
        lay.addWidget(lbl)
        lay.addSpacing(8)
        row = QHBoxLayout()
        yes = QPushButton("是：仍然保存到 C 盘")
        yes.setMinimumHeight(34)
        yes.setStyleSheet("background:#2f7d32; color:white; font-weight:bold;")
        no = QPushButton("否：换个盘存 / 不存储")
        no.setMinimumHeight(34)
        no.setStyleSheet("background:#c62828; color:white; font-weight:bold;")
        yes.clicked.connect(lambda: self._done(IDYES))
        no.clicked.connect(lambda: self._done(IDNO))
        row.addWidget(yes)
        row.addWidget(no)
        lay.addLayout(row)

    def _done(self, rid):
        self.result_id = rid
        self.accept()


class RootFolderDialog(QDialog):
    """用户根目录新文件夹拦截：保留 / 搬移并创建链接 / 稍后再问。"""

    def __init__(self, title, text, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.resize(560, 380)
        self.result_id = IDCANCEL
        lay = QVBoxLayout(self)
        lbl = QLabel(text)
        lbl.setWordWrap(True)
        lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lbl.setStyleSheet("font-size:13px; line-height:150%;")
        lay.addWidget(lbl)
        lay.addSpacing(10)
        keep = QPushButton("保留在 C 盘（以后不再问）")
        keep.setMinimumHeight(34)
        keep.setStyleSheet("background:#2f7d32; color:white; font-weight:bold;")
        move = QPushButton("搬到其他盘（C 盘立刻释放）")
        move.setMinimumHeight(34)
        move.setStyleSheet("background:#1565c0; color:white; font-weight:bold;")
        later = QPushButton("稍后再问（1 小时后提醒）")
        later.setMinimumHeight(30)
        keep.clicked.connect(lambda: self._done(IDYES))
        move.clicked.connect(lambda: self._done(IDNO))
        later.clicked.connect(lambda: self._done(IDCANCEL))
        lay.addWidget(keep)
        lay.addWidget(move)
        lay.addWidget(later)

    def _done(self, rid):
        self.result_id = rid
        self.accept()


class LinkDiskDialog(QDialog):
    """联动盘提示：给这个软件换个「仓库」，C 盘只留门牌号。

    只做选择，不执行任何文件操作 —— 用户点「好」之后才去选盘、才搬数据。
    """

    LINK = "link"
    LATER = "later"
    NEVER = "never"

    def __init__(self, title, text, app_name="", parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.resize(600, 520)
        self.action = self.LATER
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 18)
        lay.setSpacing(10)

        h = QLabel(f"给「{app_name}」建一个联动盘？" if app_name else "建一个联动盘？")
        h.setStyleSheet(f"font-size:{GT.human_font(17)}pt;font-weight:700;")
        lay.addWidget(h)

        lbl = QLabel(text)
        lbl.setWordWrap(True)
        lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lbl.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        lbl.setStyleSheet(
            f"font-size:{GT.human_font(12.5)}pt;line-height:150%;"
            f"color:{GT.C['ink2']};background:#F7F9FC;border:1px solid #E6ECF5;"
            "border-radius:8px;padding:12px;")
        lay.addWidget(lbl, 1)

        b_link = QPushButton("好，建联动盘（下一步选放哪个盘）")
        b_link.setMinimumHeight(42)
        b_link.setStyleSheet(
            "background:#1565c0;color:white;font-weight:bold;font-size:14px;"
            "border-radius:8px;")
        b_later = QPushButton("先不用，过几天再问我")
        b_later.setMinimumHeight(34)
        b_never = QPushButton("这个软件以后别再问")
        b_never.setMinimumHeight(30)
        b_never.setStyleSheet(f"color:{GT.C['ink3']};border:none;")
        b_link.clicked.connect(lambda: self._done(self.LINK))
        b_later.clicked.connect(lambda: self._done(self.LATER))
        b_never.clicked.connect(lambda: self._done(self.NEVER))
        lay.addWidget(b_link)
        lay.addWidget(b_later)
        lay.addWidget(b_never)

    def _done(self, action):
        self.action = action
        self.accept()


class BlockedAppDialog(QDialog):
    """命中用户自定义限制规则：搬到别的盘 / 这次放C盘 / 删除 / 解除限制。"""

    MOVE = "move"
    KEEP = "keep"
    DELETE = "delete"
    UNBLOCK = "unblock"

    def __init__(self, title, text, rule_name="", parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.resize(580, 400)
        self.action = self.KEEP
        lay = QVBoxLayout(self)
        lbl = QLabel(text)
        lbl.setWordWrap(True)
        lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lbl.setStyleSheet("font-size:13px; line-height:150%;")
        lay.addWidget(lbl)
        lay.addSpacing(10)

        b_move = QPushButton("搬到别的盘（推荐，C 盘立刻腾出来）")
        b_move.setMinimumHeight(36)
        b_move.setStyleSheet("background:#1565c0; color:white; font-weight:bold;")
        b_keep = QPushButton("这次就放 C 盘（仅此一次）")
        b_keep.setMinimumHeight(32)
        b_del = QPushButton("不下载 / 不安装（删除刚写入的内容）")
        b_del.setMinimumHeight(32)
        b_del.setStyleSheet("color:#c62828;")
        nm = rule_name or "这个软件"
        b_unblock = QPushButton(f"解除限制：以后允许「{nm}」存到 C 盘")
        b_unblock.setMinimumHeight(30)
        b_move.clicked.connect(lambda: self._done(self.MOVE))
        b_keep.clicked.connect(lambda: self._done(self.KEEP))
        b_del.clicked.connect(lambda: self._done(self.DELETE))
        b_unblock.clicked.connect(lambda: self._done(self.UNBLOCK))
        lay.addWidget(b_move)
        lay.addWidget(b_keep)
        lay.addWidget(b_del)
        lay.addSpacing(6)
        lay.addWidget(b_unblock)

    def _done(self, act):
        self.action = act
        self.accept()


class AddRuleDialog(QDialog):
    """添加一条软件限制规则：从电脑里已安装/已下载的软件中选，或手动输入。"""

    def __init__(self, preset_name="", preset_keywords=None, sample_path="", parent=None):
        super().__init__(parent)
        self.setWindowTitle("添加软件限制")
        self.setModal(True)
        self.resize(600, 560)
        self.sample_path = sample_path or ""
        lay = QVBoxLayout(self)

        # ---- 第一步：从电脑里选（不盲猜）----
        lay.addWidget(QLabel("第一步：从你的电脑里选要限制的软件（列表里有就直接选）："))
        self.ed_search = QLineEdit()
        self.ed_search.setPlaceholderText("输入名字过滤，比如 kugou / 酷狗 / steam")
        self.ed_search.textChanged.connect(self._filter_list)
        lay.addWidget(self.ed_search)

        self.lst_apps = QListWidget()
        self.lst_apps.setMinimumHeight(200)
        self.lst_apps.setAlternatingRowColors(True)
        self.lst_apps.currentItemChanged.connect(self._on_pick)
        lay.addWidget(self.lst_apps, 1)
        self.lab_src = QLabel("（正在扫描你电脑里的软件…）")
        self.lab_src.setStyleSheet("color:#888; font-size:12px;")
        self.lab_src.setWordWrap(True)
        lay.addWidget(self.lab_src)

        lay.addSpacing(8)
        # ---- 第二步：名称 + 关键词（自动填好，可改）----
        lay.addWidget(QLabel("第二步：确认名称和识别关键词（自动填好，可改）："))
        lay.addWidget(QLabel("软件名称："))
        self.ed_name = QLineEdit(preset_name)
        self.ed_name.setPlaceholderText("选好上面一个软件后自动填；也可以自己写，比如「酷狗音乐」")
        lay.addWidget(self.ed_name)
        lay.addWidget(QLabel("识别关键词（写入路径里含任一个就算命中，逗号分隔）："))
        self.ed_kw = QLineEdit(", ".join(preset_keywords or []))
        self.ed_kw.setPlaceholderText("选好上面一个软件后自动填")
        lay.addWidget(self.ed_kw)
        self.lab_preview = QLabel("")
        self.lab_preview.setStyleSheet("color:#666; font-size:12px;")
        self.lab_preview.setWordWrap(True)
        lay.addWidget(self.lab_preview)
        self.ed_name.textChanged.connect(self._preview)
        self._preview()

        lay.addSpacing(6)
        row = QHBoxLayout()
        ok = QPushButton("添加")
        ok.setMinimumHeight(36)
        ok.setStyleSheet("background:#2f7d32; color:white; font-weight:bold;")
        cancel = QPushButton("取消")
        cancel.setMinimumHeight(36)
        ok.clicked.connect(self.accept)
        cancel.clicked.connect(self.reject)
        row.addWidget(ok)
        row.addWidget(cancel)
        lay.addLayout(row)

        # 异步填充软件列表（注册表 + AppData + 下载的安装包）
        QTimer.singleShot(30, self._load_apps)

    # ---------- 软件列表 ----------
    def _load_apps(self):
        """从注册表 / AppData / 下载 读出已安装软件，填充列表。"""
        try:
            apps = guard_rules.list_installed_apps()
        except Exception:
            apps = []
        self.lst_apps.clear()
        if not apps:
            self.lab_src.setText("没扫描到已安装的软件，你可以在下面手动输入软件名。")
            return
        for a in apps:
            text = f"{a['name']}　—　{a['source']}"
            it = QListWidgetItem(text)
            it.setData(Qt.UserRole, a)
            tip_parts = [f"名称：{a['name']}"]
            if a.get("path"):
                tip_parts.append(f"位置：{a['path']}")
            if a.get("publisher"):
                tip_parts.append(f"发布者：{a['publisher']}")
            it.setToolTip("\n".join(tip_parts))
            self.lst_apps.addItem(it)
        self.lab_src.setText(f"已列出 {len(apps)} 个（点一下选中，名称关键词自动填好）")
        # 如果一开始带了预设（右键添加），尝试在列表里高亮匹配项
        if self.sample_path:
            self._prefill_from_sample()

    def _filter_list(self, text):
        t = (text or "").strip().lower()
        for i in range(self.lst_apps.count()):
            it = self.lst_apps.item(i)
            a = it.data(Qt.UserRole) or {}
            hay = (a.get("name", "") + " " + " ".join(a.get("keywords", []))).lower()
            it.setHidden(bool(t) and t not in hay)

    def _on_pick(self, cur, _prev):
        """点选列表中的一个软件 → 自动填名称和关键词。"""
        if cur is None:
            return
        a = cur.data(Qt.UserRole) or {}
        nm = a.get("name", "").replace("（安装包）", "").strip()
        self.ed_name.setText(nm)
        kws = list(a.get("keywords", []))
        # 手动预设的关键词（比如右键添加带来的）也并进来
        for k in [x.strip() for x in self.ed_kw.text().replace("，", ",").split(",") if x.strip()]:
            if k.lower() not in [x.lower() for x in kws]:
                kws.append(k)
        self.ed_kw.setText(", ".join(kws[:10]))
        self.lab_src.setText(f"已选中：{a.get('name','')}　（{a.get('source','')}）"
                             + (f"　位置：{a.get('path','')}" if a.get('path') else ""))

    def _prefill_from_sample(self):
        """右键添加时，按样本路径/名称在列表里找最像的一项并选中。"""
        want = (self.ed_name.text() or "").lower()
        kw0 = [k.lower() for k in guard_rules._keywords_from_sample(self.sample_path)]
        best = None
        for i in range(self.lst_apps.count()):
            it = self.lst_apps.item(i)
            a = it.data(Qt.UserRole) or {}
            hay = (a.get("name", "") + " " + " ".join(a.get("keywords", []))).lower()
            if want and want in hay:
                best = it
                break
            if any(k and k in hay for k in kw0):
                best = it
                break
        if best is not None:
            self.lst_apps.setCurrentItem(best)

    def _preview(self):
        try:
            kws = guard_rules._auto_keywords(self.ed_name.text())
            self.lab_preview.setText(
                "自动关键词：" + ("、".join(kws) if kws else "（先选一个软件或输入名称）"))
        except Exception:
            self.lab_preview.setText("")

    def values(self):
        kws = [k.strip() for k in self.ed_kw.text().replace("，", ",").split(",") if k.strip()]
        return self.ed_name.text().strip(), kws


class RulesDialog(QDialog):
    """软件限制规则管理：添加 / 删除 / 启用停用。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("软件存储限制 — 我自己定的规则")
        self.setModal(True)
        self.resize(640, 420)
        lay = QVBoxLayout(self)
        tip = QLabel(
            "下面这些规则全部由你自己添加，软件不预置任何品牌名单。\n"
            "命中后：写入 C 盘的内容会先问你，再由你选一个盘搬走。")
        tip.setStyleSheet("color:#555; font-size:12px;")
        tip.setWordWrap(True)
        lay.addWidget(tip)

        self.tree = QTreeWidget()
        self.tree.setColumnCount(4)
        self.tree.setHeaderLabels(["软件名称", "识别关键词", "命中次数", "启用"])
        self.tree.setRootIsDecorated(False)
        self.tree.setAlternatingRowColors(True)
        self.tree.setColumnWidth(0, 150)
        self.tree.setColumnWidth(1, 260)
        self.tree.setColumnWidth(2, 80)
        self.tree.setColumnWidth(3, 50)
        lay.addWidget(self.tree, 1)

        row = QHBoxLayout()
        b_add = QPushButton("➕ 添加软件")
        b_add.setMinimumHeight(32)
        b_add.setStyleSheet("background:#2f7d32; color:white; font-weight:bold;")
        b_del = QPushButton("🗑 删除选中")
        b_del.setMinimumHeight(32)
        b_toggle = QPushButton("启用 / 停用")
        b_toggle.setMinimumHeight(32)
        b_close = QPushButton("关闭")
        b_close.setMinimumHeight(32)
        b_add.clicked.connect(self._add)
        b_del.clicked.connect(self._del)
        b_toggle.clicked.connect(self._toggle)
        b_close.clicked.connect(self.accept)
        row.addWidget(b_add)
        row.addWidget(b_del)
        row.addWidget(b_toggle)
        row.addStretch(1)
        row.addWidget(b_close)
        lay.addLayout(row)
        self._reload()

    def _reload(self):
        import guard_rules
        self.tree.clear()
        for r in guard_rules.rules.rules:
            it = QTreeWidgetItem([
                r.get("name", ""),
                "、".join(r.get("keywords", [])),
                str(r.get("hits", 0)),
                "✅" if r.get("enabled", True) else "—",
            ])
            it.setData(0, Qt.UserRole, r.get("id"))
            self.tree.addTopLevelItem(it)

    def _add(self):
        import guard_rules
        dlg = AddRuleDialog(parent=self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        name, kws = dlg.values()
        if not name:
            return
        guard_rules.rules.add(name, kws)
        self._reload()

    def _del(self):
        import guard_rules
        it = self.tree.currentItem()
        if not it:
            return
        rid = it.data(0, Qt.UserRole)
        if bridge.ask(APP_NAME, f"删除这条限制吗？\n\n{it.text(0)}", "yesno",
                      "question", default="否") == IDYES:
            guard_rules.rules.remove(rid)
            self._reload()

    def _toggle(self):
        import guard_rules
        it = self.tree.currentItem()
        if not it:
            return
        rid = it.data(0, Qt.UserRole)
        cur = it.text(3) == "✅"
        guard_rules.rules.set_enabled(rid, not cur)
        self._reload()


class DrivePickDialog(QDialog):
    """二级选择：选其他本地盘 / 浏览文件夹 / 取消(不存储) / 仍放C盘。"""

    CHOICE_DRIVE = "drive"
    CHOICE_BROWSE = "browse"
    CHOICE_DELETE = "delete"
    CHOICE_KEEP = "keep"
    CHOICE_CANCEL = "cancel"

    def __init__(self, title, hint, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.resize(520, 420)
        self.choice = self.CHOICE_CANCEL
        self.picked_root = None

        lay = QVBoxLayout(self)
        head = QLabel(hint)
        head.setWordWrap(True)
        lay.addWidget(head)
        lay.addWidget(QLabel("请选择存放位置（按剩余空间排序）："))

        self.lst = QListWidget()
        targets = self._targets()
        for name, root in targets:
            QListWidgetItem(f"💾  {name}", self.lst)
            item = self.lst.item(self.lst.count() - 1)
            item.setData(Qt.UserRole, root)
        if not targets:
            QListWidgetItem("（未检测到 C 盘以外的本地硬盘）", self.lst)
            self.lst.setEnabled(False)
        lay.addWidget(self.lst, 1)

        btns = QVBoxLayout()
        b_pick = QPushButton("存到这里")
        b_pick.setStyleSheet("background:#2f7d32; color:white; font-weight:bold;")
        b_pick.setMinimumHeight(32)
        b_browse = QPushButton("浏览文件夹…（自选任意位置）")
        b_browse.setMinimumHeight(32)
        b_delete = QPushButton("取消：不安装、不下载、不存储（删除刚写入的内容）")
        b_delete.setStyleSheet("color:#c62828;")
        b_delete.setMinimumHeight(32)
        b_keep = QPushButton("返回：还是留在 C 盘")
        b_keep.setMinimumHeight(28)
        for b in (b_pick, b_browse, b_delete, b_keep):
            btns.addWidget(b)
        lay.addLayout(btns)

        def cur_root():
            it = self.lst.currentItem()
            return it.data(Qt.UserRole) if it else None

        b_pick.clicked.connect(lambda: self._finish(self.CHOICE_DRIVE, cur_root()))
        b_browse.clicked.connect(self._browse)
        b_delete.clicked.connect(lambda: self._finish(self.CHOICE_DELETE, None))
        b_keep.clicked.connect(lambda: self._finish(self.CHOICE_KEEP, None))

    def _targets(self):
        import string, ctypes
        out = []
        for letter in string.ascii_uppercase:
            if letter == "C":
                continue
            root = f"{letter}:\\"
            if not os.path.exists(root):
                continue
            if ctypes.windll.kernel32.GetDriveTypeW(root) != 3:
                continue
            out.append((f"{letter} 盘（剩余 {engine.human_size(engine.drive_free(root))}）",
                        f"{letter}:\\C盘守卫接收"))
        # 用户在 config.json 里配置过的自定义目标排前面
        cfg_targets = []
        g = _guard_ref
        if g:
            for name, p in g.config.get("转移目标", {}).items():
                if p and len(p) >= 2 and p[1] == ":":
                    cfg_targets.append((f"{name}（{p}）", p))
        return cfg_targets + out

    def _browse(self):
        start = self._targets()[0][1][:2] + "\\" if self._targets() else ""
        d = QFileDialog.getExistingDirectory(self, "选择保存位置", start)
        if d:
            self._finish(self.CHOICE_DRIVE, d)

    def _finish(self, choice, root):
        if choice == self.CHOICE_DRIVE and not root:
            QMessageBox.information(self, APP_NAME, "请先在列表里选中一个位置。")
            return
        self.choice = choice
        self.picked_root = root
        self.accept()


# ============================================================
# GUI 版守卫引擎（覆写交互流程）
# ============================================================

_guard_ref = None


class GuiGuard(engine.Guard):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.today = guard_today.TodayScanner(APP_DIR)
        self._blocked_last = {}      # 用户限制规则的冷却记录：rule_id -> (时间, 上次选择)

    # ---------- 写入询问（改版）----------
    def ask_write(self, items):
        total = sum(s for _, s in items)
        if self.auto_choice:
            return "keep"
        if len(items) == 1:
            p, s = items[0]
            head = (f"有 1 个新文件要存进 C 盘，需要你同意：\n\n"
                    f"📄 文件：{p.name}\n"
                    f"💾 大小：{engine.human_size(s)}\n"
                    f"📁 位置：{p.parent}\n"
                    f"🏷️ 来源：{guard_today.guess_app(str(p))}\n")
        else:
            head = f"有 {len(items)} 个新文件要存进 C 盘，合计 {engine.human_size(total)}：\n\n"
            for pp, ss in items[:6]:
                head += f"  · {pp.name}（{engine.human_size(ss)}）\n"
            if len(items) > 6:
                head += f"  · …… 等共 {len(items)} 个\n"
        text = head + "\n" + engine.space_report(total)
        res = bridge.dialog({"type": "ask_write",
                             "title": "C盘守卫 — 有新文件要写入 C 盘", "text": text})
        if res.get("choice") == IDYES:
            return "keep"
        if res.get("choice") == IDNO:
            # ---- 二级选择 ----
            return self._secondary_choice(items, total)
        return "keep"

    def _secondary_choice(self, items, total):
        names = "、".join(p.name for p, _ in items[:3])
        if len(items) > 3:
            names += " 等"
        hint = (f"这些内容将不存入 C 盘（共 {len(items)} 项，{engine.human_size(total)}）：\n{names}\n\n"
                "选择存放位置，或取消本次存储。")
        res = bridge.dialog({"type": "secondary",
                             "title": "C盘守卫 — 选择存放位置", "hint": hint})
        if res.get("action") == DrivePickDialog.CHOICE_DRIVE:
            return res.get("root")
        if res.get("action") == DrivePickDialog.CHOICE_DELETE:
            return "DELETE"
        return "keep"

    # ---------- 用户自定义限制：命中的先走这里 ----------
    def handle_write(self, items):
        """分流：命中用户自己加的限制规则 → 走限制流程；其余走常规询问。"""
        known = []
        for p, s in items:
            try:
                if p.exists():
                    known.append((p, p.stat().st_size))
            except OSError:
                continue
        if not known:
            return
        try:
            import guard_rules
            blocked, rest = {}, []
            for p, s in known:
                app = guard_today.guess_app(str(p))
                r = guard_rules.rules.match(str(p), app)
                if r:
                    blocked.setdefault(r["id"], []).append((p, s))
                else:
                    rest.append((p, s))
            for rid, group in blocked.items():
                self._handle_blocked(group, guard_rules.rules.get(rid))
            if rest:
                self._handle_normal_write(rest)
        except Exception:
            self._handle_normal_write(known)

    def _handle_blocked(self, items, rule):
        """命中用户自定义规则：提示 → 用户选择（含选盘）→ 执行。"""
        if not rule:
            return self._handle_normal_write(items)
        name = rule.get("name", "这个软件")
        rid = rule.get("id", "")
        now = time.time()
        # 冷却：同一条规则 90 秒内只问一次，其余沿用上次的选择
        last = self._blocked_last.get(rid)
        if last and now - last[0] < 90 and last[1] != BlockedAppDialog.MOVE:
            return self._apply_block_choice(last[1], items, rule)

        total = sum(s for _, s in items)
        if len(items) == 1:
            p, s = items[0]
            detail = (f"📄 内容：{p.name}\n"
                      f"💾 大小：{engine.human_size(s)}\n"
                      f"📁 位置：{p.parent}\n")
        else:
            detail = f"共 {len(items)} 项，合计 {engine.human_size(total)}\n"
            for pp, ss in items[:5]:
                detail += f"  · {pp.name}（{engine.human_size(ss)}）\n"
            if len(items) > 5:
                detail += f"  · …… 等共 {len(items)} 项\n"
        text = (f"你自己设置过：不允许「{name}」存到 C 盘。\n"
                f"现在检测到它正在往 C 盘写入：\n\n{detail}\n"
                "想怎么处理？选一个：")
        res = bridge.dialog({"type": "app_block",
                             "title": f"C盘守卫 — 你限制过「{name}」",
                             "text": text, "rule_name": name})
        act = res.get("action") or BlockedAppDialog.KEEP
        self._blocked_last[rid] = (now, act)
        self._apply_block_choice(act, items, rule)

    def _apply_block_choice(self, act, items, rule):
        """执行用户在限制提示里的选择。"""
        name = rule.get("name", "这个软件")
        if act == BlockedAppDialog.UNBLOCK:
            import guard_rules
            guard_rules.rules.remove(rule.get("id", ""))
            self._blocked_last.pop(rule.get("id", ""), None)
            for p, s in items:
                self.log("限制", p.name, s, f"解除限制-{name}")
            bridge.info(APP_NAME, f"已解除限制，以后「{name}」可以正常存到 C 盘。")
            return

        if act == BlockedAppDialog.KEEP:
            for p, s in items:
                self.log("限制", p.name, s, f"本次放行-{name}")
                try:
                    self.today.record_event(str(p), s)
                except Exception:
                    pass
            return

        if act == BlockedAppDialog.DELETE:
            ok = bridge.ask(APP_NAME,
                            f"确定不让「{name}」把内容存进 C 盘吗？\n\n"
                            f"这 {len(items)} 项会立即从 C 盘删除（相当于拦截下载/安装）。",
                            "yesno", "warning", default="否")
            if ok != IDYES:
                return
            deleted, failed = 0, 0
            for p, s in items:
                try:
                    if p.is_dir():
                        shutil.rmtree(p, ignore_errors=True)
                        if p.exists():
                            raise OSError
                    else:
                        p.unlink()
                    deleted += 1
                    self.log("限制", p.name, s, f"按限制删除-{name}")
                except OSError:
                    failed += 1
                    self.log("限制", p.name, s, f"删除失败-保留C盘-{name}")
            msg = f"已拦截 {deleted} 项，C 盘没有被占用。"
            if failed:
                msg += f"\n{failed} 项删除失败（正被占用），已留在 C 盘。"
            bridge.info(APP_NAME, msg)
            return

        if act == BlockedAppDialog.MOVE:
            total = sum(s for _, s in items)
            root = self.pick_drive(
                "C盘守卫 — 选择搬移位置",
                f"把「{name}」的这些内容（{len(items)} 项，"
                f"{engine.human_size(total)}）搬到哪个盘？\n\n"
                + ("搬走后原位置会留一个链接，软件照常使用，C 盘空间立即释放。"
                   if self.config.get("搬家后原位置留链接", False)
                   else "搬走后 C 盘原位置清空、不再保留，C 盘空间立即释放。"))
            if not root:
                for p, s in items:
                    self.log("限制", p.name, s, f"未选盘-保留C盘-{name}")
                return
            moved, failed = 0, 0
            for p, s in items:
                try:
                    dest = (self.move_dir_junction(p, root) if p.is_dir()
                            else self.move_file(p, root))
                except Exception:
                    dest = ""
                if dest:
                    moved += 1
                    self.log("限制", p.name, s, f"按限制搬到{Path(root).anchor}", dest)
                else:
                    failed += 1
                    self.log("限制", p.name, s, f"搬移失败-保留C盘-{name}")
            msg = f"已按你的限制，把 {moved} 项「{name}」的内容移到 {Path(root).anchor}"
            if failed:
                msg += f"\n{failed} 项搬移失败（可能在被软件占用），已保留在 C 盘。"
            bridge.info(APP_NAME, msg)
            return

        self._handle_normal_write(items)

    # ---------- 写入处理（常规询问）----------
    def _handle_normal_write(self, items):
        known = []
        for p, s in items:
            try:
                if p.exists():
                    known.append((p, p.stat().st_size))
            except OSError:
                continue
        if not known:
            return
        total = sum(s for _, s in known)
        decision = self.ask_write(known)

        if decision == "DELETE":
            ok = bridge.ask(APP_NAME,
                            f"确定不存储这 {len(known)} 项吗？\n\n"
                            "它们会立即从 C 盘删除（相当于拦截下载/安装）。\n"
                            "注意：如果对方软件还在写入，可能删除失败。",
                            "yesno", "warning", default="否")
            if ok == IDYES:
                deleted, failed = 0, 0
                for p, s in known:
                    try:
                        p.unlink()
                        deleted += 1
                        self.log("写入", p.name, s, "用户选择不存储-已删除")
                    except OSError:
                        failed += 1
                        self.log("写入", p.name, s, "删除失败-保留C盘")
                msg = f"已拦截删除 {deleted} 项，未占用 C 盘。"
                if failed:
                    msg += f"\n{failed} 项删除失败（正被占用），已保留在 C 盘。"
                bridge.info(APP_NAME, msg)
            return

        if decision == "mute":
            for p, _ in known:
                self.log("写入", p.name, 0, "永久同意(不再提示)", str(p))
            return
        if decision == "keep":
            for p, s in known:
                self.log("写入", p.name, s, "同意保留")
                try:
                    self.today.record_event(str(p), s)
                except Exception:
                    pass
            return

        moved = 0
        for p, s in known:
            dest = self.move_file(p, decision)
            if dest:
                moved += 1
                self.log("写入", p.name, s, f"转移到{Path(decision).anchor}", dest)
            else:
                self.log("写入", p.name, s, "转移失败-保留原地")
        if moved:
            bridge.info(APP_NAME,
                        f"{moved} 个文件已移到 {Path(decision).anchor}，C 盘不再占用。\n\n"
                        f"位置：{Path(decision)}\\{known[0][0].parent.name}")

    # ---------- 选盘对话框（聚合/安装搬家用）----------
    def pick_drive(self, title, hint):
        res = bridge.dialog({"type": "pick_drive", "title": title, "hint": hint})
        if res.get("action") == DrivePickDialog.CHOICE_DRIVE:
            return res.get("root")
        return None

    # ---------- 用户根目录新文件夹拦截（v5.1）----------
    def ask_root_folder(self, p, size):
        if self.auto_choice:
            return "keep"
        keep = bool(self.config.get("搬家后原位置留链接", False))
        tail = ("选择「搬到其他盘」后：文件夹实体移到其他盘，原位置留一个透明链接，\n"
                "相关软件照常使用，C 盘空间立即释放。"
                if keep else
                "选择「搬到其他盘」后：文件夹整体移到其他盘，\n"
                "C 盘原位置清空、不再保留任何东西。")
        text = (f"你的用户目录里出现一个新文件夹，可能又有一个软件要把东西存进 C 盘：\n\n"
                f"📁 文件夹：{p.name}\n"
                f"📦 已占用：{engine.human_size(size)}\n"
                f"📍 位置：{p.parent}\n"
                f"🏷️ 疑似来源：{guard_today.guess_app(str(p) + p.name)}\n\n{tail}")
        res = bridge.dialog({"type": "root_folder",
                             "title": "C盘守卫 — 用户目录出现新文件夹", "text": text})
        c = res.get("choice")
        if c == IDYES:
            return "keep"
        if c == IDNO:
            root = self.pick_drive("C 盘守卫 — 选择搬移位置",
                                   f"把文件夹 {p.name} 搬到哪个盘？")
            return root if root else "skip"
        return "skip"

    # ---------- 联动盘提醒（v6.15）----------
    def ask_link_disk(self, item):
        """软件首次被使用 / 数据超过阈值时的主动提醒。

        返回 ("link", 目标盘) / ("later", "") / ("never", "")，执行仍交给引擎。
        """
        if self.auto_choice:
            return ("later", "")
        app = item.get("app") or {}
        name = app.get("name") or "这个软件"
        text = guard_linkdisk.explain(
            app, item.get("size", 0), item.get("dirs") or [],
            item.get("trigger", ""))
        res = bridge.dialog({"type": "link_disk",
                             "title": "C盘守卫 — 给它建一个联动盘？",
                             "app_name": name, "text": text})
        act = res.get("action") or LinkDiskDialog.LATER
        if act == LinkDiskDialog.LINK:
            root = self.pick_drive(
                "C 盘守卫 — 数据放哪个盘",
                f"把「{name}」的数据放到哪个盘？\n"
                "C 盘只留一个门牌号，软件照旧能用；以后新数据也自动落到这个盘。")
            if not root:
                return ("later", "")
            return ("link", root)
        if act == LinkDiskDialog.NEVER:
            return ("never", "")
        return ("later", "")


# ============================================================
# 主窗口
# ============================================================

# ============================================================
# 可排序的树节点
# ============================================================

class SortItem(QTreeWidgetItem):
    """支持按任意列正确排序的行。

    每一列都可以塞一个"排序键"（数字按数值、文本按字符串），
    存在 Qt.UserRole+1 上；0 列（复选框）之外的列也能点表头排序。
    """

    ROLE = Qt.UserRole + 1

    def set_key(self, col: int, key):
        self.setData(col, self.ROLE, key)

    def __lt__(self, other):
        tw = self.treeWidget()
        col = tw.sortColumn() if tw is not None else 0
        if isinstance(other, SortItem):
            a = self.data(col, self.ROLE)
            b = other.data(col, self.ROLE)
            if a is not None and b is not None:
                try:
                    return a < b
                except TypeError:
                    return str(a) < str(b)
        # 注意：不能调用 super().__lt__()——PySide6 里基类实现会重新进入
        # 本 Python 重写，造成无限递归。降级为按显示文本比较。
        try:
            return str(self.text(col)) < str(other.text(col))
        except Exception:
            return False


class _ElasticTree(QTreeWidget):
    """表格：让指定的一列随窗口宽度自动伸缩，其余列保持固定宽度，
    整表绝不超出可用宽度（也就不会出现右侧被裁掉 / 横向滚动条）。

    为什么需要它：QHeaderView 自带的 Stretch 列有个坑——它的最小宽度等于
    内容自然宽度。路径一长，"自适应列"反而把整张表撑出右侧边界。
    改成普通固定列 + 在 resize 时手动分配剩余宽度，行为就完全可控了。
    """

    def __init__(self, elastic_col=1, fixed_sum=0, min_elastic=120, parent=None):
        super().__init__(parent)
        self._elastic_col = elastic_col
        self._fixed_sum = int(fixed_sum)
        self._min_elastic = int(min_elastic)

    def sizeHint(self):
        """宽度方向不受内容影响（否则一条长路径就能把整页撑出右侧边界）。"""
        s = super().sizeHint()
        return QSize(min(s.width(), 320), s.height())

    def minimumSizeHint(self):
        s = super().minimumSizeHint()
        return QSize(min(s.width(), 120), s.height())

    def resizeEvent(self, e):
        super().resizeEvent(e)
        try:
            avail = self.viewport().width()
            want = max(self._min_elastic, avail - self._fixed_sum)
            if abs(self.columnWidth(self._elastic_col) - want) > 2:
                self.setColumnWidth(self._elastic_col, want)
        except Exception:
            pass


class MainWindow(QMainWindow):
    scan_progress = Signal(int, str)
    scan_done = Signal(dict)
    move_done = Signal(int, int, int, str, str)   # moved_files, freed, failed, msgs, dest_root
    clean_scan_done = Signal(object)              # 日志清理扫描结果 dict
    clean_scan_progress = Signal(int, str)        # 日志清理扫描进度
    clean_done = Signal(int, int, int, str)       # freed, ok_count, fail_count, msgs
    legacy_progress = Signal(str)                 # 存量盘点进度
    legacy_done = Signal(dict)                    # 存量盘点完成
    # ---- v6.14 软件迁移向导 / 来源归因（后台线程 → 主线程）----
    migrate_apps_done = Signal(object)            # 可迁移软件清单
    migrate_plan_done = Signal(object)            # 迁移计划 dict
    migrate_apply_done = Signal(object)           # 执行结果 dict
    migrate_rollback_done = Signal(object)        # 回滚结果 dict
    migrate_progress = Signal(str)                # 进度文案
    attr_detail_done = Signal(object)             # 来源详情 dict
    # ---- v6.15 联动盘 ----
    link_scan_done = Signal(object)               # 体检结果 {"added","total"}
    link_job_done = Signal(str, object)           # ("make"/"undo", 结果 dict)
    # ---- v6.20 系统缓存清理 ----
    sysclean_scan_done = Signal(object)           # 系统缓存扫描结果 dict

    def __init__(self, guard: GuiGuard, minimized=False):
        super().__init__()
        self.guard = guard
        self.scanner = guard.today
        self.setWindowTitle(f"{APP_NAME} · 桌面版 v{APP_VERSION} — 正在守护 C 盘")
        self.resize(1180, 720)
        self.setMinimumSize(1000, 640)
        self.scan_thread = None
        self._tray_hinted = False
        # ---- 存量盘点 ----
        self.legacy = guard_legacy.LegacyScanner(APP_DIR)
        self._install = guard_legacy.load_install_time(APP_DIR)
        self.legacy_thread = None
        self._legacy_cancel = None

        # ============ 左侧栏 + 右侧页面（新 UI）============
        root = QWidget()
        self.setCentralWidget(root)
        root_lay = QHBoxLayout(root)
        root_lay.setContentsMargins(0, 0, 0, 0)
        root_lay.setSpacing(0)

        # ---- 侧栏 ----
        side = QFrame()
        side.setObjectName("sidebar")
        side.setFixedWidth(GT.SIDEBAR_W)
        side.setStyleSheet(
            f"QFrame#sidebar{{background:{GT.C['paper']};"
            f"border-right:1px solid {GT.C['line']};}}")
        s = QVBoxLayout(side)
        s.setContentsMargins(14, 18, 14, 14)
        s.setSpacing(4)

        brand = QHBoxLayout()
        bl = QLabel()
        bl.setPixmap(GT.brand_pixmap(34))
        bl.setFixedSize(34, 34)
        bt = QVBoxLayout()
        bt.setSpacing(0)
        t1 = QLabel("C盘守卫")
        t1.setStyleSheet(f"font-weight:700;font-size:{GT.human_font(16)}pt;")
        t2 = QLabel(f"桌面版 v{APP_VERSION}")
        t2.setStyleSheet(f"color:{GT.C['ink3']};font-size:{GT.human_font(11)}pt;")
        bt.addWidget(t1)
        bt.addWidget(t2)
        brand.addWidget(bl)
        brand.addSpacing(9)
        brand.addLayout(bt)
        brand.addStretch(1)
        s.addLayout(brand)
        s.addSpacing(16)

        # 导航 + 页面
        self.nav = {}
        self._nav_index = {}
        self.stack = QStackedWidget()
        pages = (
            ("overview",   "概况",     self._build_home_tab()),
            ("today",      "今日新增", self._build_today_tab()),
            ("legacy",     "存量盘点", self._build_legacy_tab()),
            ("clean",      "日志清理", self._build_clean_tab()),
            ("sysclean",   "系统缓存", self._build_sysclean_tab()),
            ("guardlog",   "守卫记录", self._build_log_tab()),
            ("quarantine", "隔离区",   self._build_quar_tab()),
            ("migrate",    "软件迁移", self._build_migrate_tab()),
            ("linkdisk",   "联动盘",   self._build_linkdisk_tab()),
            ("settings",   "设置",     self._build_settings_tab()),
        )
        for i, (key, title, page_w) in enumerate(pages):
            nb = GT.NavButton(key, title)
            nb.clicked.connect(lambda _c=False, k=key: self._goto_page(k))
            s.addWidget(nb)
            self.nav[key] = nb
            self._nav_index[key] = i
            # 每个页面都套一层滚动区：窗口高度不够时可以滚动查看，
            # 布局不再压缩控件，保证所有文字完整可见、不被遮挡。
            self.stack.addWidget(self._scroll_wrap(page_w))
        s.addStretch(1)

        # 守护徽标
        badge = QFrame()
        badge.setStyleSheet(
            f"QFrame{{background:{GT.C['green_soft']};"
            f"border:1px solid #CFE8D8;border-radius:12px;}}")
        bl2 = QHBoxLayout(badge)
        bl2.setContentsMargins(12, 10, 12, 10)
        bl2.setSpacing(9)
        dot = QLabel()
        pdot = QPixmap(9, 9)
        pdot.fill(Qt.GlobalColor.transparent)
        _p = QPainter(pdot)
        _p.setRenderHint(QPainter.RenderHint.Antialiasing)
        _p.setBrush(QColor(GT.C["green"]))
        _p.setPen(Qt.PenStyle.NoPen)
        _p.drawEllipse(0, 0, 9, 9)
        _p.end()
        dot.setPixmap(pdot)
        tx = QVBoxLayout()
        tx.setSpacing(0)
        g1 = QLabel("正在守护 C 盘")
        g1.setStyleSheet(f"font-weight:600;font-size:{GT.human_font(13)}pt;")
        g2 = QLabel("本地运行 · 不联网")
        g2.setStyleSheet(f"color:{GT.C['ink3']};font-size:{GT.human_font(11)}pt;")
        tx.addWidget(g1)
        tx.addWidget(g2)
        bl2.addWidget(dot)
        bl2.addLayout(tx)
        s.addWidget(badge)

        # ---- 右侧页面容器 ----
        right = QWidget()
        right_lay = QVBoxLayout(right)
        right_lay.setContentsMargins(24, 18, 24, 20)
        right_lay.setSpacing(0)
        right_lay.addWidget(self.stack)
        root_lay.addWidget(side)
        root_lay.addWidget(right, 1)

        self._goto_page("overview")

        self.scan_progress.connect(self._on_scan_progress)
        self.scan_done.connect(self._on_scan_done)
        self.move_done.connect(self._after_move)
        self.clean_scan_done.connect(self._on_clean_scan_done)
        self.clean_scan_progress.connect(self._on_clean_scan_progress)
        self.clean_done.connect(self._on_clean_done)
        self.legacy_progress.connect(self._on_legacy_progress)
        self.legacy_done.connect(self._on_legacy_done)
        self.migrate_apps_done.connect(self._on_migrate_apps)
        self.migrate_plan_done.connect(self._on_migrate_plan)
        self.migrate_apply_done.connect(self._on_migrate_apply)
        self.migrate_rollback_done.connect(self._on_migrate_rollback)
        self.migrate_progress.connect(self._on_migrate_progress)
        self.attr_detail_done.connect(self._on_attr_detail)
        self.link_scan_done.connect(self._on_link_scan_done)
        self.link_job_done.connect(self._on_link_job_done)
        self.sysclean_scan_done.connect(self._on_sysclean_scan_done)

        # 枚举本机磁盘，初始化"检测位置"下拉
        self._reload_drive_combo()

        # 托盘
        self.tray = QSystemTrayIcon(self)
        icon = QIcon(str(ICON_PATH)) if ICON_PATH.exists() else \
            self.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon)
        self.tray.setIcon(icon)
        menu = QMenu()
        act_show = QAction("显示主界面", self)
        act_show.triggered.connect(self.show_up)
        act_scan = QAction("扫描今日新增", self)
        act_scan.triggered.connect(self.start_scan)
        act_quit = QAction("退出守卫（停止保护）", self)
        act_quit.triggered.connect(self.real_quit)
        menu.addAction(act_show)
        menu.addAction(act_scan)
        menu.addSeparator()
        menu.addAction(act_quit)
        self.tray.setContextMenu(menu)
        self.tray.setToolTip(f"{APP_NAME} — 正在后台守护 C 盘")
        self.tray.activated.connect(self._tray_activated)
        self.tray.show()

        if minimized:
            self.hide()
        else:
            self.show()

        # 启动即先显示上次结果（秒开，不让用户盯着空白等），再后台刷新
        QTimer.singleShot(150, self._show_today_cache)
        QTimer.singleShot(1200, self.start_scan)
        # 每 60 秒自动刷新记录/今日列表
        self.auto_timer = QTimer(self)
        self.auto_timer.timeout.connect(self._auto_refresh)
        self.auto_timer.start(60000)
        # 每 30 分钟检查一次：是否到了自动清理日志的时间
        self.clean_timer = QTimer(self)
        self.clean_timer.timeout.connect(self._auto_clean_check)
        self.clean_timer.start(1800000)
        QTimer.singleShot(6000, self._auto_clean_check)

        # 存量盘点：进入就有上次的结果可看（没有就显示一句引导）
        QTimer.singleShot(1500, self._fill_legacy_overview)
        QTimer.singleShot(1600, self._fill_legacy_rows)
        # 环境自检：等引擎监听线程起来之后再刷新一次
        QTimer.singleShot(2500, self.refresh_selfcheck)

    # ---------- 概况 ----------
    @staticmethod
    def _scroll_wrap(w):
        """把页面装进滚动区：窗口不够高时改成滚动，绝不让布局把文字压没。"""
        sa = QScrollArea()
        sa.setWidget(w)
        sa.setWidgetResizable(True)
        sa.setFrameShape(QFrame.Shape.NoFrame)
        # 页面只允许竖向滚动；横向靠表格 stretch 列自适应，长路径省略号截断
        sa.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        sa.setStyleSheet(
            "QScrollArea{background:transparent;border:none;}"
            "QScrollArea>QWidget>QWidget{background:transparent;}")
        # 所有自动折行的文字标签都允许水平收缩——
        # wordWrap 只管"显示时折行"，不管最小宽度；
        # 不设这一项，一句带长路径的提示就能把整页撑出右侧边界。
        for lab in w.findChildren(QLabel):
            if lab.wordWrap():
                lab.setSizePolicy(QSizePolicy.Policy.Ignored,
                                  QSizePolicy.Policy.Preferred)
        return sa

    def _page_head(self, title, sub, right=None):
        """设计稿风格的页头：大标题 + 灰字副标题（右侧可放按钮/药丸）。"""
        head = QHBoxLayout()
        hv = QVBoxLayout()
        hv.setSpacing(2)
        h1 = QLabel(title)
        h1.setStyleSheet(f"font-size:{GT.human_font(20)}pt;font-weight:700;")
        s = QLabel(sub)
        s.setStyleSheet(f"color:{GT.C['ink3']};font-size:{GT.human_font(13)}pt;")
        hv.addWidget(h1)
        hv.addWidget(s)
        head.addLayout(hv)
        head.addStretch(1)
        if right is not None:
            head.addWidget(right)
        return head

    def _build_home_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(14)

        # ---- 页头 ----
        head = QHBoxLayout()
        hv = QVBoxLayout()
        hv.setSpacing(2)
        h1 = QLabel("概况")
        h1.setStyleSheet(f"font-size:{GT.human_font(20)}pt;font-weight:700;")
        sub = QLabel("C 盘今天的样子，一眼看完")
        sub.setStyleSheet(f"color:{GT.C['ink3']};font-size:{GT.human_font(13)}pt;")
        hv.addWidget(h1)
        hv.addWidget(sub)
        head.addLayout(hv)
        head.addStretch(1)
        head.addWidget(GT.pill("守护引擎运行中", "ok"))
        lay.addLayout(head)

        # ---- 大卡片：环形仪表盘 + 数值 ----
        hero = QFrame()
        hero.setProperty("card", True)
        hl = QHBoxLayout(hero)
        hl.setContentsMargins(28, 20, 28, 20)
        hl.setSpacing(32)
        self.gauge = GT.Gauge()
        hl.addWidget(self.gauge, 0, Qt.AlignmentFlag.AlignVCenter)

        info = QVBoxLayout()
        info.setSpacing(5)
        ht = QHBoxLayout()
        h2 = QLabel("C 盘 · 系统")
        h2.setStyleSheet(f"font-size:{GT.human_font(18)}pt;font-weight:700;")
        ht.addWidget(h2)
        self.home_pill = QLabel("良好")
        self._style_home_pill("ok")
        ht.addWidget(self.home_pill)
        ht.addStretch(1)
        info.addLayout(ht)

        nums = QHBoxLayout()
        nums.setSpacing(30)

        def _num(key):
            v = QLabel("—")
            f = v.font()
            f.setPointSize(GT.human_font(22))
            f.setBold(True)
            v.setFont(f)
            # 大数字必须完整显示：按 "888.8" 的实际字体宽度预留最小宽度，
            # 窗口再窄也不允许被压缩成 "42" / "59." 这种残字
            v.setMinimumWidth(QFontMetrics(f).horizontalAdvance("888.8") + 18)
            k = QLabel(key)
            k.setStyleSheet(f"color:{GT.C['ink3']};font-size:{GT.human_font(12)}pt;")
            c = QVBoxLayout()
            c.setSpacing(0)
            c.addWidget(v)
            c.addWidget(k)
            return c, v

        c1, self.home_used = _num("已用")
        c2, self.home_total = _num("总容量")
        c3, self.home_free = _num("剩余")
        for c in (c1, c2, c3):
            nums.addLayout(c)
        nums.addStretch(1)
        info.addLayout(nums)

        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(10)
        info.addWidget(self.bar)
        self.lbl_disk = QLabel()
        self.lbl_disk.setStyleSheet(
            f"color:{GT.C['ink3']};font-size:{GT.human_font(12)}pt;")
        self.lbl_disk.setWordWrap(True)     # 长文本折行，不撑宽页面
        info.addWidget(self.lbl_disk)

        self.lbl_engine = QLabel("写入询问、删除保护、安装哨兵都在正常值班")
        self.lbl_engine.setStyleSheet(
            f"color:{GT.C['ink2']};font-size:{GT.human_font(13)}pt;")
        self.lbl_engine.setWordWrap(True)
        info.addWidget(self.lbl_engine)
        hl.addLayout(info, 1)
        lay.addWidget(hero)

        # ---- 环境自检卡（v6.11）：换电脑后一眼看出为什么没拦截 ----
        lay.addWidget(self._build_selfcheck_card())

        # ---- 全部磁盘总览 ----
        lay.addWidget(GT.section_title("全部磁盘总览"))
        self.drive_box = QFrame()
        self.drive_box.setProperty("card", True)
        self.drive_lay = QVBoxLayout(self.drive_box)
        self.drive_lay.setContentsMargins(0, 0, 0, 0)
        self.drive_lay.setSpacing(0)
        lay.addWidget(self.drive_box)

        # ---- 提示 ----
        self.home_tip = QLabel()
        self.home_tip.setStyleSheet(
            f"background:{GT.C['green_mist']};border:1px solid #D8EADF;"
            f"border-radius:10px;padding:11px 15px;color:{GT.C['ink2']};"
            f"font-size:{GT.human_font(13)}pt;")
        self.home_tip.setWordWrap(True)
        lay.addWidget(self.home_tip)

        # ---- 快捷操作 ----
        quick = QHBoxLayout()
        quick.setSpacing(12)
        for text, kind, fn in (("立体体检（生成报告）", "primary", self._do_dashboard),
                               ("本周周报", None, self._do_weekly),
                               ("打开日志文件夹", None, self._open_logdir)):
            b = GT.style_button(QPushButton(text), kind)
            b.setMinimumHeight(42)
            b.clicked.connect(fn)
            quick.addWidget(b)
        lay.addLayout(quick)

        # ---- 脚注 ----
        notes = QLabel(
            "· 弹出写入询问时：选「是」＝仍存 C 盘；选「否」＝换其他盘 / 不存储。\n"
            "· 点右上角 × 只是最小化到托盘，守卫仍在后台保护 C 盘。\n"
            "· 真正退出：托盘图标右键 →「退出守卫」。")
        notes.setStyleSheet(
            f"color:{GT.C['ink3']};font-size:{GT.human_font(12)}pt;"
            f"border-top:1px dashed {GT.C['line2']};padding-top:12px;")
        notes.setWordWrap(True)
        lay.addWidget(notes)
        lay.addStretch(1)

        self._refresh_home()          # 内部会一并刷新「全部磁盘总览」
        return w

    # ---------- 环境自检（v6.11：换电脑排障） ----------
    def _build_selfcheck_card(self):
        card = QFrame()
        card.setProperty("card", True)
        v = QVBoxLayout(card)
        v.setContentsMargins(22, 16, 22, 16)
        v.setSpacing(10)

        head = QHBoxLayout()
        t = QLabel("环境自检")
        t.setStyleSheet(f"font-size:{GT.human_font(15)}pt;font-weight:700;")
        sub = QLabel("换电脑后如果「读不到 C 盘 / 不弹拦截」，看这里就能定位原因")
        sub.setStyleSheet(f"color:{GT.C['ink3']};font-size:{GT.human_font(12)}pt;")
        sub.setWordWrap(True)
        head.addWidget(t)
        head.addSpacing(10)
        head.addWidget(sub, 1)
        self.sc_pill = QLabel("检测中…")
        self.sc_pill.setStyleSheet(
            f"background:{GT.C['blue_soft']};color:#2A5C8F;font-weight:600;"
            f"font-size:{GT.human_font(12)}pt;border-radius:10px;padding:3px 12px;")
        head.addWidget(self.sc_pill)
        v.addLayout(head)

        self.sc_text = QLabel()
        self.sc_text.setWordWrap(True)
        self.sc_text.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        self.sc_text.setStyleSheet(
            f"font-size:{GT.human_font(12)}pt;color:{GT.C['ink2']};line-height:150%;")
        v.addWidget(self.sc_text)

        btns = QHBoxLayout()
        btns.addStretch(1)
        b1 = GT.style_button(QPushButton("重新检测"), None)
        b1.clicked.connect(self.refresh_selfcheck)
        b2 = GT.style_button(QPushButton("复制诊断信息"), None)
        b2.clicked.connect(self._copy_selfcheck)
        b1.setMinimumHeight(36)
        b2.setMinimumHeight(36)
        btns.addWidget(b1)
        btns.addWidget(b2)
        v.addLayout(btns)
        return card

    def _selfcheck_lines(self, for_copy=False):
        """收集环境自检信息。for_copy=True 时输出纯文本（复制给开发者排查）。"""
        g = self.guard
        br = []
        br.append(f"程序版本：v{APP_VERSION}（高速扫描引擎 · "
                   f"{guard_fastscan.default_workers()} 线程并发）")
        try:
            import platform
            br.append("操作系统：{} {}".format(
                platform.system(), platform.win32_ver()[0]))
        except Exception:
            pass
        br.append("当前用户目录（USERPROFILE）：{}".format(
            os.environ.get("USERPROFILE", "?")))
        br.append("数据目录：{}（{}）".format(
            APP_DIR, "便携模式·exe同目录" if APP_DIR.parent == EXE_DIR
            or APP_DIR == EXE_DIR else "已回退到 LOCALAPPDATA（exe 位置只读）"))

        cfgp = engine.CONFIG_PATH
        br.append("配置文件：{}（{}）".format(
            cfgp, "已生成本机配置" if cfgp.exists() else "尚未生成（首次运行会自动生成）"))

        roots = g.config.get("全盘监控根", [])
        br.append("监控范围：{}（系统盘全盘，系统目录自动排除；排除词 {} 条）".format(
            "、".join(roots) if roots else "未配置！",
            len(g.config.get("排除路径关键词", []))))
        mon = g.config.get("监控目录", {})
        miss = [k for k, v in mon.items() if v and not os.path.isdir(v)]
        br.append("重点目录：{} 个，{} 存在".format(
            len(mon), "全部" if not miss else "有缺失: " + ",".join(miss)))

        ws = getattr(g, "watchers", [])
        if ws:
            ok = sum(1 for w in ws if w.ok)
            errs = "; ".join("{}: {}".format(w.root, w.error)
                             for w in ws if not w.ok and w.error)
            br.append("监听线程：{} 个，正常 {} 个{}".format(
                len(ws), ok, "" if not errs else "，异常 → " + errs))
        else:
            br.append("监听线程：0 个 —— 全盘拦截未启动！")

        # v6.20：扩容检测 + 引导（明确不做分区操作，只提示 + 引导到系统工具）
        try:
            _drv = engine.disk_state()
            if guard_drives.has_recovery_partition() and _drv.get("pct", 0) >= 88:
                br.append("扩容提示：检测到系统恢复分区迹象，且 C 盘已用 {:.0f}%。"
                          "本软件不动磁盘分区；若确需扩容，请用系统「磁盘管理」或第三方分区工具，"
                          "处理前务必备份重要数据。".format(_drv.get("pct", 0)))
        except Exception:
            pass
        return br

    def refresh_selfcheck(self):
        """刷新概况页的环境自检卡。"""
        if not hasattr(self, "sc_text"):
            return
        try:
            br = self._selfcheck_lines()
            ok_watch = bool(getattr(self.guard, "watchers", [])) and \
                any(w.ok for w in self.guard.watchers)
            cfg_ok = engine.CONFIG_PATH.exists()
            if ok_watch and cfg_ok:
                self.sc_text.setText("\n".join("· " + x for x in br))
                self.sc_pill.setText("✓ 本机适配正常，拦截已生效")
                self.sc_pill.setStyleSheet(
                    f"background:{GT.C['green_soft']};color:{GT.C['green_deep']};"
                    f"font-weight:600;font-size:{GT.human_font(12)}pt;"
                    f"border-radius:10px;padding:3px 12px;")
            else:
                self.sc_text.setText(
                    "\n".join("· " + x for x in br) +
                    "\n❗ 拦截未生效：若是 Windows 提示「已保护你的电脑」，请点「更多信息」"
                    "→「仍要运行」；若被杀毒软件拦截，请把 C盘守卫.exe 加入信任。")
                self.sc_pill.setText("⚠ 拦截未生效")
                self.sc_pill.setStyleSheet(
                    f"background:{GT.C['red_soft']};color:#A03030;"
                    f"font-weight:600;font-size:{GT.human_font(12)}pt;"
                    f"border-radius:10px;padding:3px 12px;")
        except Exception:
            pass

    def _copy_selfcheck(self):
        try:
            txt = "C盘守卫环境诊断（{}）\n".format(
                datetime.datetime.now().strftime("%Y-%m-%d %H:%M")) + \
                "\n".join(self._selfcheck_lines(for_copy=True))
            QApplication.clipboard().setText(txt)
            QMessageBox.information(self, "已复制",
                                    "诊断信息已复制到剪贴板，可直接粘贴发给开发者排查。")
        except Exception as e:
            QMessageBox.warning(self, "复制失败", str(e))

    def _style_home_pill(self, kind):
        colors = {"ok": (GT.C["green_soft"], GT.C["green_deep"]),
                  "warn": (GT.C["amber_soft"], "#9A6A14"),
                  "bad": (GT.C["red_soft"], "#A03030"),
                  "info": (GT.C["blue_soft"], "#2A5C8F")}
        bg, fg = colors.get(kind, colors["ok"])
        self.home_pill.setStyleSheet(
            f"background:{bg};color:{fg};font-weight:600;"
            f"font-size:{GT.human_font(12)}pt;border-radius:10px;padding:3px 12px;")

    def _refresh_all_drives(self):
        """概况页「全部磁盘总览」：每块盘一行 + 健康色条 + 一键查看今日新增。"""
        if not hasattr(self, "drive_lay"):
            return
        # 清掉旧内容
        while self.drive_lay.count():
            item = self.drive_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
            elif item.layout() is not None:
                lay = item.layout()
                while lay.count():
                    sub = lay.takeAt(0)
                    if sub.widget() is not None:
                        sub.widget().deleteLater()

        try:
            drives = guard_drives.list_drives()
        except Exception:
            drives = []
        # 让概况页总是能看到最新的盘清单
        self._drive_infos_for_home = drives

        if not drives:
            self.drive_lay.addWidget(QLabel("没有检测到可用磁盘。"))
            return

        grid = QGridLayout()
        grid.setContentsMargins(16, 6, 16, 6)
        grid.setVerticalSpacing(4)
        grid.setColumnMinimumWidth(0, 100)
        grid.setColumnStretch(1, 1)
        grid.setColumnMinimumWidth(2, 150)
        for i, d in enumerate(drives):
            name = QLabel(f"{d['health']['icon']} {d['name']}")
            name.setStyleSheet("font-weight:bold;")
            grid.addWidget(name, i, 0)

            bar = QProgressBar()
            bar.setRange(0, 100)
            bar.setValue(int(d["pct"]))
            bar.setTextVisible(False)
            bar.setFixedHeight(8)
            bar.setStyleSheet(
                f"QProgressBar::chunk {{ background:{d['health']['color']}; }}")
            bar.setToolTip(f"占用 {d['pct']:.1f}%")
            grid.addWidget(bar, i, 1)

            txt = QLabel(
                f"已用 {engine.human_size(d['used'])} / {engine.human_size(d['total'])}"
                f"　剩 {engine.human_size(d['free'])}　{d['pct']:.0f}%")
            txt.setStyleSheet(f"color:{GT.C['ink2']};font-size:{GT.human_font(12.5)}pt;")
            txt.setWordWrap(True)          # 允许折行，窗口变窄时不撑宽页面
            grid.addWidget(txt, i, 2)

            b1 = GT.style_button(QPushButton("看它今天多了什么"), "sm")
            b1.setMinimumWidth(b1.fontMetrics().horizontalAdvance(b1.text()) + 30)
            b1.setToolTip(f"切到「今日新增」并检测 {d['letter']} 盘")
            b1.clicked.connect(lambda _c=False, L=d["letter"]: self._goto_drive(L))
            b2 = GT.style_button(QPushButton("打开该盘"), "ghost")
            b2.setMinimumWidth(b2.fontMetrics().horizontalAdvance(b2.text()) + 30)
            b2.setToolTip(f"在资源管理器里打开 {d['root']}")
            b2.clicked.connect(lambda _c=False, R=d["root"]: self._open_root(R))
            btns = QHBoxLayout()
            btns.addStretch(1)
            btns.addWidget(b1)
            btns.addWidget(b2)
            grid.addLayout(btns, i, 3)

        wrap = QWidget()
        wrap.setLayout(grid)
        self.drive_lay.addWidget(wrap)

        best = max(drives, key=lambda x: x["free"])
        if hasattr(self, "home_tip"):
            self.home_tip.setText(
                f"💡 空间最宽裕的是 {best['letter']} 盘"
                f"（剩 {engine.human_size(best['free'])}）。"
                f"把软件、下载、微信文件放到它上面，C 盘就不容易告急。")

    def _goto_page(self, key):
        """切到指定页面并同步侧栏高亮。"""
        idx = self._nav_index.get(key)
        if idx is None:
            return
        self._cur_page = key            # v6.16：记录当前页，供 _auto_refresh 分流
        self.stack.setCurrentIndex(idx)
        for k, b in self.nav.items():
            b.setChecked(k == key)
        # v6.16：概况页的数据刷新放到切页完成之后（30ms），点击瞬间零卡顿；
        # 之前数据只在 60 秒定时器里刷，等用户切回来时经常是旧的。
        if key == "overview":
            QTimer.singleShot(30, self._refresh_home)
        # v6.14：首次进入「软件迁移」页时自动加载软件列表
        if key == "migrate" and getattr(self, "mig_tree", None) is not None \
                and self.mig_tree.topLevelItemCount() == 0 \
                and not getattr(self, "_mig_loading", False):
            self._mig_refresh_apps()
        # v6.15：每次进「联动盘」页都重读档案（引擎后台可能刚建好一个）
        if key == "linkdisk":
            self._refresh_linkdisk()

    def _goto_drive(self, letter):
        """概况页按钮：切到今日新增页并把检测位置切到指定盘。"""
        try:
            idx = self.combo_drive.findData(letter)
            if idx >= 0:
                self.combo_drive.setCurrentIndex(idx)
            self._goto_page("today")
            self.show_up()
        except Exception:
            pass

    def _open_root(self, root):
        try:
            subprocess.Popen(["explorer", root])
        except Exception:
            pass

    def _refresh_home(self):
        st = engine.disk_state()
        # v6.16：数据没变就一个控件都不碰（概况页控件多，整套重排一遍
        # 上百毫秒）。切页进来时通常和上次刷新只差几 MB，直接跳过，
        # 页面切换才能做到丝滑。
        fp = (round(st["pct"], 1), st["used"], st["total"], st["free"])
        try:
            letters = [d["letter"] for d in guard_drives.list_drives()]
        except Exception:
            letters = None
        if fp == getattr(self, "_home_fp", None) and \
                letters == getattr(self, "_home_letters", None):
            return
        self._home_fp = fp
        self._home_letters = letters
        pct = st["pct"]
        if pct >= 88:
            kind, col = "bad", GT.C["red"]
        elif pct >= 75:
            kind, col = "warn", GT.C["amber"]
        else:
            kind, col = "ok", GT.C["green"]
        self.gauge.set_value(pct, col, "C 盘已用")
        self.home_used.setText(engine.human_size(st["used"]))
        self.home_total.setText(engine.human_size(st["total"]))
        self.home_free.setText(engine.human_size(st["free"]))
        self.home_free.setStyleSheet(
            f"font-size:{GT.human_font(22)}pt;font-weight:700;"
            f"color:{GT.C['green_deep']};")
        self.home_pill.setText(st["level"])
        self._style_home_pill(kind)
        self.lbl_disk.setText(
            f"已用 {engine.human_size(st['used'])} / {engine.human_size(st['total'])}"
            f"（{st['pct']:.1f}%）｜ 剩余 {engine.human_size(st['free'])}")
        self.bar.setValue(int(pct))
        self.bar.setStyleSheet(
            f"QProgressBar::chunk {{ background:{col}; border-radius:5px; }}")
        self._refresh_all_drives()

    # ---------- 今日新增 ----------
    def _build_today_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        lay.addLayout(self._page_head("今日新增", "今天写进 C 盘的东西，看清楚再决定搬不搬"))

        # ---- 第一行：检测哪个盘 + 怎么排序 ----
        top = QHBoxLayout()
        top.addWidget(QLabel("检测位置："))
        self.combo_drive = QComboBox()
        self.combo_drive.setMinimumWidth(240)
        # 下拉框跟着窗口伸展、但绝不允许被压缩：盘名文字必须完整可读
        self.combo_drive.setSizePolicy(QSizePolicy.Policy.Expanding,
                                       QSizePolicy.Policy.Fixed)
        self.combo_drive.setToolTip(
            "这里会列出你这台电脑上所有能用的盘：本地硬盘、U 盘都会自动出现。\n"
            "换一个盘，下面的列表就变成那个盘今天新增了什么。")
        self.combo_drive.currentIndexChanged.connect(self._on_drive_changed)
        top.addWidget(self.combo_drive, 1)

        top.addSpacing(12)
        top.addWidget(QLabel("排序："))
        self.combo_sort = QComboBox()
        self.combo_sort.setMinimumWidth(120)
        self.combo_sort.addItem("占用大的排前面", "size_desc")
        self.combo_sort.addItem("占用小的排前面", "size_asc")
        self.combo_sort.addItem("最新出现的排前面", "time_desc")
        self.combo_sort.addItem("最早出现的排前面", "time_asc")
        self.combo_sort.addItem("按来源应用排序", "app")
        self.combo_sort.addItem("按所在位置排序", "dir")
        self.combo_sort.addItem("要注意的排前面（搬移风险）", "risk")
        self.combo_sort.setToolTip("也可以直接点列表的表头排序（点一下升序、再点一下降序）")
        self.combo_sort.currentIndexChanged.connect(self._apply_sort)
        top.addWidget(self.combo_sort)

        top.addStretch(1)
        self.btn_scan = QPushButton("🔄 扫描今日新增")
        self.btn_scan.setMinimumHeight(30)
        self.btn_scan.clicked.connect(self.start_scan)
        top.addWidget(self.btn_scan)
        lay.addLayout(top)

        # ---- 第二行：这块盘的健康条 ----
        self.bar_drive = QProgressBar()
        self.bar_drive.setRange(0, 100)
        self.bar_drive.setTextVisible(False)
        self.bar_drive.setFixedHeight(12)
        lay.addWidget(self.bar_drive)
        self.lbl_drive = QLabel("")
        self.lbl_drive.setStyleSheet("color:#444; font-size:12px;")
        self.lbl_drive.setWordWrap(True)    # 长文本折行，不撑宽页面
        lay.addWidget(self.lbl_drive)

        self.lbl_today_summary = QLabel("今日新增：尚未扫描，点击「🔄 扫描今日新增」")
        self.lbl_today_summary.setStyleSheet("font-weight:bold;")
        self.lbl_today_summary.setWordWrap(True)
        lay.addWidget(self.lbl_today_summary)

        # 主要来源单独一行：不再和总量挤在同一行里折行重叠
        self.lbl_top_apps = QLabel("")
        self.lbl_top_apps.setStyleSheet("color:#555;")
        self.lbl_top_apps.setWordWrap(True)
        lay.addWidget(self.lbl_top_apps)

        self.lbl_scan_state = QLabel("")
        self.lbl_scan_state.setStyleSheet("color:#666;")
        self.lbl_scan_state.setWordWrap(True)
        lay.addWidget(self.lbl_scan_state)

        # ---- 列表 ----
        # 第 1 列（所在位置）随窗口宽度弹性伸缩；其余列按当前字体实际宽度计算，
        # 保证任何系统字号/DPI 下「新增日期 2026.11.01」「新增时间 00:00~23:59」
        # 都完整显示、绝不被省略号截断
        self.today_tree = _ElasticTree(elastic_col=1, fixed_sum=656, min_elastic=60)
        self.today_tree.setColumnCount(9)
        self.today_tree.setHeaderLabels(
            ["选择", "所在位置 / 内容", "来源应用", "新增日期", "新增时间",
             "大小", "占盘", "文件数", "移到别的盘会怎样？"])
        self.today_tree.setColumnWidth(1, 240)
        self.today_tree.setRootIsDecorated(True)
        self.today_tree.setAlternatingRowColors(True)
        self.today_tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.today_tree.setSortingEnabled(True)
        # 长路径/长文本省略号截断，保证所有列都在可视宽度内、不挤出横向滚动条
        self.today_tree.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.today_tree.header().setMinimumSectionSize(36)
        _fm = self.today_tree.fontMetrics()

        def _tw(sample, pad=30):
            return _fm.horizontalAdvance(sample) + pad

        _w0 = _tw("选择", 26)
        _w2 = _tw("microsoft", 24)
        _w3 = _tw("2026.11.01")
        _w4 = _tw("00:00~23:59")
        _w5 = _tw("999.9 GB", 24)
        _w6 = _tw("100.0%", 24)
        _w7 = _tw("999 个文件", 24)
        _w8 = max(_tw("移到别的盘会怎样？"), _tw("系统文件·千万别动", 24))
        for _ci, _cw in ((0, _w0), (2, _w2), (3, _w3), (4, _w4),
                         (5, _w5), (6, _w6), (7, _w7), (8, _w8)):
            self.today_tree.setColumnWidth(_ci, _cw)
        # 弹性组件里的固定列总宽同步成真实值
        self.today_tree._fixed_sum = _w0 + _w2 + _w3 + _w4 + _w5 + _w6 + _w7 + _w8
        self.today_tree.headerItem().setToolTip(
            8, "这一列是给不懂电脑的朋友看的：告诉你把这块内容搬到别的盘之后，\n"
               "会不会让软件用不了。绿色＝放心搬，红色＝千万别动。")
        self.today_tree.header().setToolTip(
            "点表头可以排序：占用 / 新增时间 / 来源应用，想怎么排就怎么排")
        self.today_tree.itemDoubleClicked.connect(self._on_today_double_click)
        self.today_tree.itemExpanded.connect(self._today_item_expanded)  # v6.16 懒加载子行
        self.today_tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.today_tree.customContextMenuRequested.connect(self._today_menu)
        lay.addWidget(self.today_tree, 1)

        # ---- 列表正下方：移动说明图例 ----
        self.lbl_move_legend = QLabel(guard_today.move_legend())
        self.lbl_move_legend.setWordWrap(True)
        self.lbl_move_legend.setStyleSheet(
            "background:#f7f9fb; border:1px solid #dde4ea; border-radius:4px;"
            "padding:6px 8px; font-size:12px;")
        self.lbl_move_legend.setToolTip(
            "看不懂没关系，记住两条就够了：\n"
            "绿色和蓝色＝可以搬；橙色＝先退出软件再搬；红色＝不要碰。")
        lay.addWidget(self.lbl_move_legend)

        # ---- 底部操作条 ----
        bot = QHBoxLayout()
        self.combo_target = QComboBox()
        self.combo_target.setMinimumWidth(170)
        self.combo_target.setToolTip("把勾选的内容搬到哪个盘（列表里会自动排掉当前这个盘）")
        b_sel_all = QPushButton("全选")
        b_sel_all.clicked.connect(lambda: self._check_all_today(True))
        b_sel_none = QPushButton("全不选")
        b_sel_none.clicked.connect(lambda: self._check_all_today(False))
        b_open = QPushButton("📂 打开所在位置")
        b_open.setMinimumHeight(30)
        b_open.clicked.connect(self.open_selected_location)
        b_open.setToolTip("在资源管理器中打开选中行的真实位置（也可双击行）")
        b_move = QPushButton("📦 一键移动所选")
        b_move.setMinimumHeight(34)
        b_move.setStyleSheet("background:#1565c0; color:white; font-weight:bold;")
        b_move.clicked.connect(self.move_selected_today)
        bot.addWidget(QLabel("移动到："))
        bot.addWidget(self.combo_target)
        bot.addWidget(b_sel_all)
        bot.addWidget(b_sel_none)
        bot.addWidget(b_open)
        bot.addStretch(1)
        bot.addWidget(b_move)
        lay.addLayout(bot)
        return w

    # ---------- 存量盘点：装守卫之前，各块盘里已经存了什么 ----------
    def _build_legacy_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        lay.addLayout(self._page_head(
            "存量盘点", "装 C 盘守卫之前，各块盘里已经存了什么"))

        # ---- 小白提示卡：先讲清楚这个页面是干什么的 ----
        tip = QLabel(
            "💡 这个页面帮你做三件事："
            "① 看清这台电脑一共有几块盘、每块盘用了多少；"
            "② 分清哪些是「装上守卫之前就有」的老数据、哪些是装上之后新增的；"
            "③ 告诉你每一块内容是什么、能不能搬到别的盘。")
        tip.setWordWrap(True)
        tip.setStyleSheet(
            "background:#eef6ff;border:1px solid #cfe3fa;border-radius:6px;"
            "padding:8px 10px;font-size:12.5px;color:#1b3f66;")
        lay.addWidget(tip)

        # ---- 第一行：分界日期 + 看哪块盘 + 按钮 ----
        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(QLabel("分界日期："))
        self.date_legacy = QDateEdit()
        self.date_legacy.setCalendarPopup(True)
        self.date_legacy.setDisplayFormat("yyyy.MM.dd")
        self.date_legacy.setFixedWidth(118)
        d0 = datetime.date.fromtimestamp(self._install["ts"])
        self.date_legacy.setDate(QDate(d0.year, d0.month, d0.day))
        self.date_legacy.setToolTip(
            "「装守卫之前」是按这个日期算的：文件放进来的时间早于这一天，"
            "就算「装守卫前就有的老数据」。\n"
            "默认填的是本程序第一次出现在这台电脑上的日期"
            f"（{guard_legacy.fmt_ts(self._install['ts'])}，{self._install['source']}）。\n"
            "想换个分界点，直接改这个日期就行，下面的数字会立刻重算，不用重新扫描。")
        self.date_legacy.dateChanged.connect(self._on_baseline_changed)
        top.addWidget(self.date_legacy)
        lab_b = QLabel("之前 = 老数据")
        lab_b.setStyleSheet(f"color:{GT.C['ink3']};font-size:{GT.human_font(12)}pt;")
        lab_b.setToolTip("文件的创建时间早于这个日期，就算「装守卫之前就有的老数据」")
        top.addWidget(lab_b)

        top.addSpacing(10)
        top.addWidget(QLabel("看哪块盘："))
        self.combo_legacy_drive = QComboBox()
        # 盘符很短，固定一个稳妥的最小宽度即可保证文字完整
        self.combo_legacy_drive.setMinimumWidth(110)
        self.combo_legacy_drive.setSizePolicy(QSizePolicy.Policy.Preferred,
                                              QSizePolicy.Policy.Fixed)
        self.combo_legacy_drive.setToolTip(
            "列出这台电脑上所有能用的盘。换一个盘，下面显示的就是那块盘的家底。")
        self.combo_legacy_drive.currentIndexChanged.connect(self._on_legacy_drive_changed)
        top.addWidget(self.combo_legacy_drive)

        top.addStretch(1)
        self.btn_legacy_scan = QPushButton("盘点这块盘")
        self.btn_legacy_scan.setMinimumHeight(30)
        self.btn_legacy_scan.setToolTip("只盘点上面选中的这一块盘，一般一两分钟")
        self.btn_legacy_scan.clicked.connect(lambda: self._start_legacy_scan(False))
        self.btn_legacy_scan_all = QPushButton("盘点所有盘")
        self.btn_legacy_scan_all.setMinimumHeight(30)
        self.btn_legacy_scan_all.setToolTip(
            "把本机所有盘都盘点一遍。盘多、文件多的时候会慢一些，需要耐心等几分钟")
        self.btn_legacy_scan_all.clicked.connect(lambda: self._start_legacy_scan(True))
        self.btn_legacy_stop = QPushButton("停止")
        self.btn_legacy_stop.setMinimumHeight(30)
        self.btn_legacy_stop.setEnabled(False)
        self.btn_legacy_stop.clicked.connect(self._stop_legacy_scan)
        top.addWidget(self.btn_legacy_scan)
        top.addWidget(self.btn_legacy_scan_all)
        top.addWidget(self.btn_legacy_stop)
        lay.addLayout(top)

        # ---- 一句话总结 ----
        self.lbl_legacy_summary = QLabel("")
        self.lbl_legacy_summary.setWordWrap(True)
        self.lbl_legacy_summary.setStyleSheet(
            f"font-size:{GT.human_font(14)}pt;font-weight:700;color:{GT.C['ink']};")
        lay.addWidget(self.lbl_legacy_summary)

        self.lbl_legacy_state = QLabel("")
        self.lbl_legacy_state.setWordWrap(True)
        self.lbl_legacy_state.setStyleSheet(f"color:{GT.C['ink3']};font-size:{GT.human_font(12)}pt;")
        lay.addWidget(self.lbl_legacy_state)

        # ---- 全盘总览：每块盘一行 ----
        lay.addWidget(GT.section_title("各块盘的总账"))
        self.legacy_overview = QTableWidget(0, 6)
        self.legacy_overview.setHorizontalHeaderLabels(
            ["盘", "已用 / 总共", "占用", "装守卫前就有", "装上后新增", "说明"])
        self.legacy_overview.verticalHeader().setVisible(False)
        self.legacy_overview.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.legacy_overview.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.legacy_overview.setAlternatingRowColors(True)
        self.legacy_overview.setFixedHeight(150)
        # 窗口变窄时，多余文字用省略号截断，不把页面撑出横向裁切
        self.legacy_overview.setTextElideMode(Qt.TextElideMode.ElideRight)
        hh = self.legacy_overview.horizontalHeader()
        hh.setMinimumSectionSize(28)
        hh.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        for i, wd in enumerate((150, 132, 52, 104, 100)):
            self.legacy_overview.setColumnWidth(i, wd)
        self.legacy_overview.setToolTip(
            "每一行是一块盘。点某一行，下面的明细就切到那块盘。\n"
            "「装守卫前就有 / 装上后新增」这两列要盘点过才有数字。")
        self.legacy_overview.cellClicked.connect(self._on_overview_clicked)
        lay.addWidget(self.legacy_overview)

        # ---- 明细：这块盘里具体是什么 ----
        det_head = QHBoxLayout()
        det_head.addWidget(GT.section_title("这块盘里都有什么（大的排前面）"))
        det_head.addStretch(1)
        b_open = QPushButton("📂 打开所在位置")
        b_open.setMinimumHeight(28)
        b_open.clicked.connect(self._legacy_open)
        b_open.setToolTip("在资源管理器里打开选中这一行所在的文件夹（也可以直接双击）")
        b_copy = QPushButton("📋 复制路径")
        b_copy.setMinimumHeight(28)
        b_copy.clicked.connect(self._legacy_copy)
        b_copy.setToolTip("把选中这一行的完整路径复制下来")
        b_go = QPushButton("➡️ 去看今天新增了什么")
        b_go.setMinimumHeight(28)
        b_go.setToolTip("切到「今日新增」页面，看看装上守卫之后又多了些什么")
        b_go.clicked.connect(lambda: self._goto_page("today"))
        det_head.addWidget(b_open)
        det_head.addWidget(b_copy)
        det_head.addWidget(b_go)
        lay.addLayout(det_head)
        # 固定列宽合计 634，第 0 列（在哪儿）随窗口宽度弹性伸缩
        self.legacy_tree = _ElasticTree(elastic_col=0, fixed_sum=634)
        self.legacy_tree.setColumnCount(8)
        self.legacy_tree.setHeaderLabels(
            ["在哪儿（文件夹）", "是什么", "多大", "占这盘多少", "多少个文件",
             "什么时候放进来的", "装守卫前就有？", "能搬到别的盘吗"])
        self.legacy_tree.setColumnWidth(0, 240)
        self.legacy_tree.setRootIsDecorated(False)
        self.legacy_tree.setAlternatingRowColors(True)
        self.legacy_tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.legacy_tree.setSortingEnabled(True)
        self.legacy_tree.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.legacy_tree.header().setMinimumSectionSize(36)
        for i, wd in enumerate((0, 104, 72, 52, 62, 108, 100, 136)):
            if i:
                self.legacy_tree.setColumnWidth(i, wd)
        self.legacy_tree.headerItem().setToolTip(
            1, "把路径翻译成一句人话：这是系统文件、软件、还是你自己的资料")
        self.legacy_tree.headerItem().setToolTip(
            6, "按「分界日期」算：这一块里有多少是装守卫之前就有的")
        self.legacy_tree.headerItem().setToolTip(
            7, "搬走会不会出问题。绿色＝放心搬，红色＝不要动")
        self.legacy_tree.itemDoubleClicked.connect(self._legacy_open)
        self.legacy_tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.legacy_tree.customContextMenuRequested.connect(self._legacy_menu)
        lay.addWidget(self.legacy_tree, 1)

        # 分类图例
        self.lbl_legacy_legend = QLabel(self._legacy_legend())
        self.lbl_legacy_legend.setWordWrap(True)
        self.lbl_legacy_legend.setStyleSheet(
            "background:#f7f9fb;border:1px solid #dde4ea;border-radius:4px;"
            "padding:6px 8px;font-size:12px;")
        lay.addWidget(self.lbl_legacy_legend)
        return w

    @staticmethod
    def _legacy_legend() -> str:
        """「是什么」这一列的颜色图例，一句话讲清各种颜色。"""
        parts = []
        for k, m in guard_legacy.KINDS.items():
            parts.append(f"<span style='color:{m['color']};font-weight:bold'>"
                         f"{m['name']}</span>")
        return ("是什么： " + "　｜　".join(parts) +
                "　　（绿色＝你自己的资料，放心搬；红色＝不要动）")

    # ---- 基准日期 ----
    def _legacy_baseline(self) -> float:
        """分界日期当天 0 点的时间戳。"""
        d = self.date_legacy.date()
        try:
            return datetime.datetime(d.year(), d.month(), d.day()).timestamp()
        except Exception:
            return time.time()

    def _legacy_drive(self) -> str:
        return (self.combo_legacy_drive.currentData()
                or getattr(self, "_cur_drive", None)
                or guard_drives.system_letter())

    def _on_baseline_changed(self, _d=None):
        """改了分界日期：用已存的盘点结果立刻重算，不用重新扫描。"""
        # 记住用户自己定的分界日，下次打开还是这个
        try:
            guard_legacy.save_install_time(APP_DIR, self._legacy_baseline(),
                                           "手动设置的分界日期")
        except Exception:
            pass
        self._fill_legacy_overview()
        self._fill_legacy_rows()

    def _reload_legacy_drive_combo(self):
        keep = getattr(self, "_legacy_cur", None) or guard_drives.system_letter()
        self.combo_legacy_drive.blockSignals(True)
        self.combo_legacy_drive.clear()
        idx = 0
        for i, d in enumerate(getattr(self, "_drive_infos", [])):
            self.combo_legacy_drive.addItem(f"{d['letter']} 盘", d["letter"])
            if d["letter"] == keep:
                idx = i
        if self.combo_legacy_drive.count() == 0:
            self.combo_legacy_drive.addItem("（没有检测到可用磁盘）", "")
        self.combo_legacy_drive.setCurrentIndex(idx)
        self.combo_legacy_drive.blockSignals(False)
        self._legacy_cur = self.combo_legacy_drive.currentData() or keep

    def _on_legacy_drive_changed(self, _i=None):
        self._legacy_cur = self.combo_legacy_drive.currentData() or self._legacy_cur
        self._fill_legacy_overview()
        self._fill_legacy_rows()

    def _on_overview_clicked(self, row, _col):
        """点总览里某一行 -> 明细切到那块盘。"""
        it = self.legacy_overview.item(row, 0)
        if it is None:
            return
        letter = it.data(Qt.ItemDataRole.UserRole)
        if not letter:
            return
        for i in range(self.combo_legacy_drive.count()):
            if self.combo_legacy_drive.itemData(i) == letter:
                self.combo_legacy_drive.setCurrentIndex(i)
                break

    # ---- 填充 ----
    def _fill_legacy_overview(self):
        """上面那张「各块盘的总账」。"""
        base = self._legacy_baseline()
        rows = guard_legacy.overview(APP_DIR, base, getattr(self, "_drive_infos", None))
        t = self.legacy_overview
        t.setRowCount(len(rows))
        for i, d in enumerate(rows):
            name = f"{d['name']}（{d['type_name']}）"
            vals = [
                name,
                f"{engine.human_size(d['used'])} / {engine.human_size(d['total'])}",
                f"{d['pct']:.0f}%",
                ("—" if d["before"] is None else engine.human_size(d["before"])),
                ("—" if d["after"] is None else engine.human_size(d["after"])),
            ]
            if not d["scanned"]:
                note = "还没盘点"
            else:
                note = f"{d['health']['icon']}{d['health']['level']} 已看清 {engine.human_size(d['found'])}"
                if d["pct"] >= 88:
                    note += " · 告急"
                elif d["pct"] >= 75:
                    note += " · 偏高"
            vals.append(note)
            for j, v in enumerate(vals):
                cell = QTableWidgetItem(v)
                if j == 0:
                    cell.setData(Qt.ItemDataRole.UserRole, d["letter"])
                    cell.setToolTip(f"{d['name']}　{d['type_name']}")
                if j == 2:
                    cell.setForeground(QColor(d["health"]["color"]))
                if j == 3 and d["before"]:
                    cell.setForeground(QColor("#1565c0"))
                if j == 4 and d["after"]:
                    cell.setForeground(QColor("#c62828"))
                if j == 5:
                    cell.setForeground(QColor("#888") if not d["scanned"]
                                       else QColor(d["health"]["color"]))
                if d["letter"] == self._legacy_drive():
                    cell.setBackground(QColor(GT.C["green_soft"]))
                t.setItem(i, j, cell)
        # 当前盘的一句话总结
        cur = None
        for d in rows:
            if d["letter"] == self._legacy_drive():
                cur = d
                break
        if cur is not None:
            self.lbl_legacy_summary.setText(
                guard_legacy.plain_summary(cur, base))
        if rows:
            never = [d["letter"] for d in rows if not d["scanned"]]
            if never and all(not d["scanned"] for d in rows):
                self.lbl_legacy_state.setText(
                    "还没有盘点过任何一块盘。点右上角的「🔍 盘点这块盘」，"
                    "第一次大概需要一到三分钟，扫完就一直能看了。")
            elif never:
                self.lbl_legacy_state.setText(
                    f"已盘点：{'、'.join(d['letter'] + ' 盘' for d in rows if d['scanned'])}　｜　"
                    f"还没盘点：{'、'.join(x + ' 盘' for x in never)}（想看就点「所有盘都盘一遍」）")
            else:
                self.lbl_legacy_state.setText(
                    "所有盘都盘点过了。改上面的日期可以随时换分界点，数字立刻重算。")

    def _fill_legacy_rows(self):
        """下面的明细：这块盘里每一块内容是什么。"""
        # v6.13：重建期间暂停重绘，防止大表卡界面
        self.legacy_tree.setUpdatesEnabled(False)
        try:
            self._fill_legacy_rows_impl()
        finally:
            self.legacy_tree.setUpdatesEnabled(True)
            self.legacy_tree.update()

    def _fill_legacy_rows_impl(self):
        t = self.legacy_tree
        # v6.16：与今日新增页同款优化——关排序批量插入，最后统一排一次
        t.setSortingEnabled(False)
        t.clear()
        letter = self._legacy_drive()
        base = self._legacy_baseline()
        sc = guard_legacy.LegacyScanner(APP_DIR, letter)
        snap = sc.load()
        rows = snap.get("rows", []) or []
        dinfo = None
        for d in getattr(self, "_drive_infos", []):
            if d["letter"] == letter:
                dinfo = d
                break
        used = (dinfo["used"] if dinfo else 0) or 0

        nodes = []                      # v6.16：攒一批，最后一次性插入
        for r in rows:
            path = r["path"]
            if os.sep == "\\":                 # 快照里可能存着 C:/xxx 的写法
                path = path.replace("/", "\\")
            # 盘根目录下的散文件，给一个一看就懂的名字
            show = path
            if len(path.rstrip("\\")) == 2 and path.rstrip("\\").endswith(":"):
                show = f"{path}（这块盘根目录下散落的文件）"
            size = int(r.get("size", 0))
            before, after = guard_legacy.split_by(r, base)
            k = guard_legacy.KINDS.get(r.get("kind") or "other", guard_legacy.KINDS["other"])
            cm = guard_legacy.can_move_text(path, guard_drives.system_letter())
            pct = (size / used * 100) if used else 0.0
            old, new = r.get("oldest"), r.get("newest")
            if old and new and guard_legacy.fmt_ts(old) == guard_legacy.fmt_ts(new):
                when = guard_legacy.fmt_ts(old)
            elif old and new:
                when = f"{guard_legacy.fmt_ts(old)} ~ {guard_legacy.fmt_ts(new)}"
            else:
                when = guard_legacy.fmt_ts(old or new)
            if before and not after:
                age = "全是老数据"
            elif after and not before:
                age = "全是新数据"
            else:
                tot = before + after or 1
                age = f"老 {before/tot*100:.0f}% ＋ 新 {after/tot*100:.0f}%"

            it = SortItem([show, k["name"], engine.human_size(size),
                           f"{pct:.1f}%" if pct >= 0.1 else "",
                           f"{int(r.get('count', 0))} 个",
                           when, age, cm["text"]])
            it.setData(0, Qt.UserRole, path)
            it.set_key(0, path.lower())
            it.set_key(1, k["name"])
            it.set_key(2, size)
            it.set_key(3, pct)
            it.set_key(4, int(r.get("count", 0)))
            it.set_key(5, float(old or 0))
            it.set_key(6, (before / size) if size else 0)
            it.set_key(7, cm["order"])
            it.setToolTip(0, path + "\n（双击打开这个文件夹）")
            it.setToolTip(1, k["tip"])
            it.setToolTip(2, f"{engine.human_size(size)}（{size:,} 字节）")
            it.setToolTip(3, f"占 {letter} 盘已用空间的 {pct:.2f}%")
            it.setToolTip(5, f"最早放进来的：{guard_legacy.fmt_dt(old) if old else '—'}\n"
                             f"最近一次改动：{guard_legacy.fmt_dt(new) if new else '—'}")
            it.setToolTip(6, f"装守卫前就有 {engine.human_size(before)}\n"
                             f"装上之后新增 {engine.human_size(after)}\n"
                             f"（分界日期 {guard_legacy.fmt_ts(base)}，按月份统计）")
            it.setToolTip(7, cm["text"] + "\n" + k["tip"])
            it.setForeground(1, QColor(k["color"]))
            it.setForeground(7, QColor(cm["color"]))
            if before and not after:
                it.setForeground(6, QColor("#1565c0"))
            elif after and not before:
                it.setForeground(6, QColor("#c62828"))
            nodes.append(it)

        t.addTopLevelItems(nodes)       # v6.16：一次插入全部行
        if not rows:
            self.lbl_legacy_state.setText(
                f"{letter} 盘还没盘点过。点上面的「🔍 盘点这块盘」，"
                f"扫完就能看清里面都是些什么。")
        t.setSortingEnabled(True)
        t.sortItems(2, Qt.SortOrder.DescendingOrder)

    # ---- 扫描 ----
    def _start_legacy_scan(self, all_drives=False):
        if self.legacy_thread and self.legacy_thread.is_alive():
            return
        base = self._legacy_baseline()
        letters = ([d["letter"] for d in getattr(self, "_drive_infos", [])]
                   if all_drives else [self._legacy_drive()])
        if not letters:
            return
        self.btn_legacy_scan.setEnabled(False)
        self.btn_legacy_scan_all.setEnabled(False)
        self.btn_legacy_stop.setEnabled(True)
        self.lbl_legacy_state.setText(
            f"正在盘点 {'、'.join(letters)} 盘（后台进行，不影响守护）…"
            "高速扫描已开启，文件再多通常十几秒～一分钟，可以先做别的事")
        cancel = threading.Event()
        self._legacy_cancel = cancel
        self._legacy_t0 = time.time()

        def work():
            t0 = time.time()
            done = []
            lock = threading.Lock()

            def one(L):
                if cancel.is_set():
                    return
                sc = guard_legacy.LegacyScanner(APP_DIR, L)
                try:
                    data = sc.scan(
                        base,
                        progress_cb=lambda n, cur, _L=L:
                            self.legacy_progress.emit(f"{_L} 盘：已发现 {n} 处 | {cur}"),
                        cancel_evt=cancel)
                except Exception as e:
                    data = {"rows": [], "total": 0, "count": 0, "err": str(e),
                            "drive": L, "baseline": base, "ts": time.time()}
                sc.save(data)
                with lock:
                    done.append(L)

            # v6.12：多块盘同时盘点（原来是一个盘扫完才轮到下一个）
            with ThreadPoolExecutor(max_workers=min(4, len(letters)),
                                    thread_name_prefix="DriveScan") as ex:
                list(ex.map(one, letters))
            self.legacy_done.emit({"letters": sorted(done), "all": all_drives,
                                   "canceled": cancel.is_set(),
                                   "seconds": time.time() - t0})

        self.legacy_thread = threading.Thread(target=work, daemon=True)
        self.legacy_thread.start()

    def _stop_legacy_scan(self):
        if self._legacy_cancel is not None:
            self._legacy_cancel.set()
        self.lbl_legacy_state.setText("正在停止…（已经盘完的盘会保留）")

    def _on_legacy_progress(self, text):
        el = time.time() - getattr(self, "_legacy_t0", time.time())
        self.lbl_legacy_state.setText(f"高速盘点中… 已用 {el:.0f}s｜" + text)

    def _on_legacy_done(self, res):
        self.btn_legacy_scan.setEnabled(True)
        self.btn_legacy_scan_all.setEnabled(True)
        self.btn_legacy_stop.setEnabled(False)
        letters = res.get("letters", [])
        if res.get("canceled"):
            self.lbl_legacy_state.setText(
                "已停止。这次盘完："
                + ("、".join(x + " 盘" for x in letters) if letters else "（无）"))
        else:
            self.lbl_legacy_state.setText(
                f"盘点完成 {datetime.datetime.now():%H:%M:%S}｜"
                f"这次盘了 {'、'.join(x + ' 盘' for x in letters) if letters else '—'}"
                + (f"｜⚡ 用时 {res['seconds']:.1f} 秒（多盘并行）"
                   if res.get("seconds") else ""))
        self._reload_drive_combo()
        self._fill_legacy_overview()
        self._fill_legacy_rows()

    # ---- 行操作 ----
    def _legacy_selected_path(self):
        it = self.legacy_tree.currentItem()
        if it is None:
            return None
        return it.data(0, Qt.UserRole) or it.text(0)

    def _legacy_open(self, *_a):
        p = self._legacy_selected_path()
        if not p:
            return
        try:
            if os.path.isdir(p):
                os.startfile(p)
            else:
                subprocess.Popen(["explorer", "/select,", os.path.normpath(p)])
        except Exception as e:
            QMessageBox.information(self, APP_NAME, f"打不开这个位置：\n{p}\n\n{e}")

    def _legacy_copy(self):
        p = self._legacy_selected_path()
        if not p:
            return
        QApplication.clipboard().setText(p)
        self.lbl_legacy_state.setText(f"已复制路径：{p}")

    def _legacy_menu(self, pos):
        it = self.legacy_tree.itemAt(pos)
        if it is None:
            return
        self.legacy_tree.setCurrentItem(it)
        menu = QMenu(self)
        a1 = QAction("📂 打开所在位置", self)
        a1.triggered.connect(self._legacy_open)
        a2 = QAction("📋 复制完整路径", self)
        a2.triggered.connect(self._legacy_copy)
        menu.addAction(a1)
        menu.addAction(a2)
        menu.exec(self.legacy_tree.viewport().mapToGlobal(pos))

    # ---------- 磁盘下拉 ----------
    @staticmethod
    def _fit_combo_width(combo, cap=460, extra=46):
        """按下拉框当前字体量出最长一项的宽度并设为最小宽，
        保证任何机器、任何字号下文字都完整显示、不被裁切。"""
        try:
            fm = combo.fontMetrics()
            need = max(
                (fm.horizontalAdvance(combo.itemText(i))
                 for i in range(combo.count())),
                default=0) + extra
            combo.setMinimumWidth(min(need, cap))
        except Exception:
            pass

    def _reload_drive_combo(self):
        """重新枚举本机磁盘，填进下拉框（并把当前选择保留下来）。"""
        self._drive_infos = guard_drives.list_drives()
        keep = getattr(self, "_cur_drive", None) or guard_drives.system_letter()
        self.combo_drive.blockSignals(True)
        self.combo_drive.clear()
        idx = 0
        for i, d in enumerate(self._drive_infos):
            # 下拉框只放短文本（详细容量见下方健康行），保证任何窗口宽度下文字完整不裁切
            gb = 2 ** 30
            tag = f" · {d['tag']}" if d.get("tag") else ""
            sys_tag = " · 系统" if d.get("is_system") else ""
            short = (f"{d['letter']} 盘{tag}{sys_tag}"
                     f"（剩 {d['free']/gb:.1f} GB / 共 {d['total']/gb:.1f} GB）")
            self.combo_drive.addItem(short, d["letter"])
            self.combo_drive.setItemData(
                i, guard_drives.brief(d), Qt.ItemDataRole.ToolTipRole)
            if d["letter"] == keep:
                idx = i
        if self.combo_drive.count() == 0:
            self.combo_drive.addItem("（没有检测到可用磁盘）", "")
        self.combo_drive.setCurrentIndex(idx)
        self.combo_drive.blockSignals(False)
        # 按当前字体量出最长一项的宽度，设成下拉框最小宽：
        # 任何机器、任何字号下，盘名文字都完整显示、不被裁切
        self._fit_combo_width(self.combo_drive)
        self._cur_drive = self.combo_drive.currentData() or keep
        if self.scanner is not None:
            self.scanner.set_drive(self._cur_drive)
        self._refresh_drive_bar()
        self._refresh_target_combo()
        # 存量盘点页面的盘符下拉同步刷新
        try:
            self._reload_legacy_drive_combo()
        except Exception:
            pass

    def _on_drive_changed(self, _idx=None):
        letter = self.combo_drive.currentData()
        if not letter:
            return
        self._cur_drive = letter
        self.scanner.set_drive(letter)
        self._refresh_drive_bar()
        self._refresh_target_combo()
        # 立刻显示这块盘上一次的扫描结果（没有也不报错）
        try:
            data = self.scanner.load()
            self._fill_today(data.get("items", []) or [])
            n = len(data.get("items", []) or [])
            self.lbl_scan_state.setText(
                f"已切换到 {letter} 盘｜显示上次结果（{n} 项），"
                f"点「🔄 扫描今日新增」可重新扫一遍")
        except Exception:
            pass

    def _cur_drive_info(self):
        for d in getattr(self, "_drive_infos", []):
            if d["letter"] == getattr(self, "_cur_drive", None):
                return d
        return None

    def _refresh_drive_bar(self):
        d = self._cur_drive_info()
        if d is None:
            self.bar_drive.setValue(0)
            self.lbl_drive.setText("")
            return
        self.bar_drive.setValue(int(d["pct"]))
        color = d["health"]["color"]
        self.bar_drive.setStyleSheet(f"QProgressBar::chunk {{ background:{color}; }}")
        self.lbl_drive.setText(
            f"{d['name']}　{d['type_name']}　"
            f"已用 {engine.human_size(d['used'])} / 共 {engine.human_size(d['total'])}"
            f"（{d['pct']:.1f}%）　剩余 {engine.human_size(d['free'])}　"
            f"{d['health']['icon']}{d['health']['level']}"
            + ("　⚠️ 空间告急，建议清理或搬移" if d["pct"] >= 88 else
               "　（占用偏高，留意一下）" if d["pct"] >= 75 else ""))

    def _refresh_target_combo(self):
        """目标盘下拉：列出除当前盘外的所有盘，按剩余空间从大到小。"""
        cur = getattr(self, "_cur_drive", None)
        alts = [d for d in getattr(self, "_drive_infos", [])
                if d["letter"] != cur and d["free"] > 0]
        alts.sort(key=lambda x: -x["free"])
        self._drives = []
        self.combo_target.blockSignals(True)
        self.combo_target.clear()
        for d in alts:
            dest = f"{d['root']}C盘守卫接收"
            self._drives.append(dest)
            self.combo_target.addItem(
                f"{d['letter']} 盘（剩余 {engine.human_size(d['free'])}）", dest)
        if not self._drives:
            self.combo_target.addItem("（没有其他可用盘）", "")
        self._fit_combo_width(self.combo_target, cap=340)

    # ---------- 排序 ----------
    def _apply_sort(self, _idx=None):
        mode = self.combo_sort.currentData()
        if not mode:
            return
        mapping = {
            "size_desc": (5, Qt.SortOrder.DescendingOrder),
            "size_asc": (5, Qt.SortOrder.AscendingOrder),
            "time_desc": (4, Qt.SortOrder.DescendingOrder),
            "time_asc": (4, Qt.SortOrder.AscendingOrder),
            "app": (2, Qt.SortOrder.AscendingOrder),
            "dir": (1, Qt.SortOrder.AscendingOrder),
            "risk": (8, Qt.SortOrder.DescendingOrder),
        }
        col, order = mapping.get(mode, (5, Qt.SortOrder.DescendingOrder))
        self.today_tree.sortItems(col, order)

    def _show_today_cache(self):
        """v6.12：先把上次扫描结果摆出来（毫秒级），后台再高速刷新。"""
        try:
            data = self.scanner.load()
            items = data.get("items", []) or []
            if items:
                self._fill_today(items)
                self.lbl_scan_state.setText(
                    f"已载入上次结果（{len(items)} 项）｜后台正在高速刷新…")
        except Exception:
            pass

    def start_scan(self):
        if self.scan_thread and self.scan_thread.is_alive():
            return
        self.btn_scan.setEnabled(False)
        drv = getattr(self, "_cur_drive", "C")
        self.lbl_scan_state.setText(
            f"正在扫描 {drv} 盘（后台进行，不影响守护）…" +
            ("（高速扫描已开启，通常十几秒～一分钟）" if drv != guard_drives.system_letter() else ""))
        cancel = threading.Event()
        self._scan_cancel = cancel
        self._scan_t0 = time.time()

        def work():
            t0 = time.time()
            try:
                _deep = bool(self.guard.config.get("深度来源识别", False))
                data = self.scanner.scan(progress_cb=lambda n, cur:
                                         self.scan_progress.emit(n, cur),
                                         cancel_evt=cancel, deep=_deep)
            except Exception as e:
                data = {"items": [], "total_size": 0, "count": 0,
                        "err": str(e)}
            data = dict(data)
            data["scan_seconds"] = time.time() - t0
            data["day"] = datetime.date.today().isoformat()
            self.scanner.save(data)
            self.scan_done.emit(data)

        self.scan_thread = threading.Thread(target=work, daemon=True)
        self.scan_thread.start()

    def _on_scan_progress(self, n, cur):
        # 路径太长时中间省略，避免把整页撑宽、把别的文字挤出屏幕
        cur = str(cur or "")
        if len(cur) > 66:
            cur = cur[:30] + " … " + cur[-30:]
        el = time.time() - getattr(self, "_scan_t0", time.time())
        self.lbl_scan_state.setText(
            f"高速扫描中… 已用 {el:.1f}s，已发现 {n} 项 | {cur}")

    def _on_scan_done(self, data):
        self._today_fp = (data.get("day"), len(data.get("items") or []),
                          data.get("total_size"), data.get("ts"))
        self.btn_scan.setEnabled(True)
        drv = getattr(self, "_cur_drive", "")
        self.lbl_scan_state.setText(
            f"{drv} 盘扫描完成 {datetime.datetime.now():%H:%M:%S}｜共 {data['count']} 项，"
            f"合计 {engine.human_size(data['total_size'])}"
            + (f"｜⚡ 用时 {data['scan_seconds']:.1f} 秒"
               f"（{guard_fastscan.default_workers()} 线程并发）"
               if data.get("scan_seconds") else ""))
        self._refresh_drive_bar()
        self._fill_today(data.get("items", []))

    @staticmethod
    def _fmt_time(ts):
        """完整时间：2026.11.01  00:30"""
        try:
            return datetime.datetime.fromtimestamp(float(ts)).strftime("%Y.%m.%d  %H:%M")
        except Exception:
            return ""

    @staticmethod
    def _fmt_date(ts):
        """仅日期：2026.11.01"""
        try:
            return datetime.datetime.fromtimestamp(float(ts)).strftime("%Y.%m.%d")
        except Exception:
            return ""

    @staticmethod
    def _fmt_hm(ts):
        """仅时分：00:30"""
        try:
            return datetime.datetime.fromtimestamp(float(ts)).strftime("%H:%M")
        except Exception:
            return ""

    def _group_date_text(self, r):
        """分组的「新增日期」列：同一天只显示一个日期；跨天显示日期区间。"""
        f, l = r.get("first_ts"), r.get("last_ts")
        if not (f or l):
            return ""
        if not (f and l):
            return self._fmt_date(f or l)
        try:
            d1 = datetime.datetime.fromtimestamp(float(f)).date()
            d2 = datetime.datetime.fromtimestamp(float(l)).date()
        except Exception:
            return self._fmt_date(f or l)
        if d1 == d2:
            return self._fmt_date(f)
        # 跨天区间：同年时后段省略年份，紧凑显示（2026.10.30~11.01）
        if d1.year == d2.year:
            return (f"{self._fmt_date(f)}~"
                    f"{datetime.datetime.fromtimestamp(float(l)).strftime('%m.%d')}")
        return f"{self._fmt_date(f)}~{self._fmt_date(l)}"

    def _group_hm_text(self, r):
        """分组的「新增时间」列：同一时刻只显示一个；否则显示 最早~最晚（紧凑写法）。"""
        f, l = r.get("first_ts"), r.get("last_ts")
        if not (f or l):
            return ""
        if not (f and l) or abs(float(l) - float(f)) < 60:
            return self._fmt_hm(f or l)
        return f"{self._fmt_hm(f)}~{self._fmt_hm(l)}"

    def _fill_today(self, items):
        # v6.13：重建期间暂停重绘——几千行也不会把界面卡住
        self.today_tree.setUpdatesEnabled(False)
        try:
            self._fill_today_impl(items)
        finally:
            self.today_tree.setUpdatesEnabled(True)
            self.today_tree.update()

    def _fill_today_impl(self, items):
        # v6.16：重建期间关闭排序。之前排序开着逐条 addTopLevelItem，
        # 每插一行就触发一次全表重排，1500 行就是 O(n²)——这是切换页面
        # 和扫描完成时卡顿的最大来源。改为：关排序 → 批量插入 → 统一排一次。
        self.today_tree.setSortingEnabled(False)
        self.today_tree.clear()
        self._today_items = items
        by_path = {it["path"]: it for it in items}
        rows = guard_today.TodayScanner.aggregate(items)

        # 占盘百分比的分母：这块盘已用掉的空间
        dinfo = self._cur_drive_info()
        denom = (dinfo["used"] if dinfo else 0) or 0
        denom_gb = denom / 2 ** 30 if denom else 0

        apps = {}
        for it in items:
            apps[it["app"]] = apps.get(it["app"], 0) + it.get("size", 0)
        top = sorted(apps.items(), key=lambda x: -x[1])[:5]
        drv = getattr(self, "_cur_drive", "")
        total = sum(i.get("size", 0) for i in items)
        head = f"{drv} 盘今日新增：" if drv else "今日新增："
        self.lbl_today_summary.setText(
            f"{head}{len(items)} 项 / {engine.human_size(total)}"
            f"　（占该盘已用空间的 "
            f"{(total/denom*100 if denom else 0):.1f}%）")
        # 主要来源单独一行显示，避免和总量挤在一起折行重叠
        self.lbl_top_apps.setText(
            ("主要来源：" + "、".join(
                f"{a}（{engine.human_size(s)}）" for a, s in top)) if top else "")

        nodes = []                      # v6.16：攒一批，最后一次性插入
        for r in rows:
            pct = (r["size"] / denom * 100) if denom else 0.0
            pct_txt = f"{pct:.1f}%" if pct >= 0.1 else (
                "<0.1%" if r["size"] > 0 else "")
            ts = r.get("last_ts") or r.get("first_ts") or 0
            dstr = self._group_date_text(r)
            tstr = self._group_hm_text(r)
            risk = r.get("risk") or guard_today.move_risk(
                r["dir"], r["app"], bool(r.get("is_dir")),
                guard_drives.system_letter())

            node = SortItem(["", r["dir"], r["app"],
                             dstr,
                             tstr,
                             engine.human_size(r["size"]),
                             pct_txt,
                             f"{r['count']} 个文件",
                             risk["text"]])
            node.setFlags(node.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            node.setCheckState(0, Qt.CheckState.Unchecked)
            node.setData(0, Qt.UserRole, r)
            # 排序键：数值按数值，文本按文本
            node.set_key(1, r["dir"].lower())
            node.set_key(2, r["app"])
            node.set_key(3, float(ts or 0))
            node.set_key(4, float(ts or 0))
            node.set_key(5, int(r["size"]))
            node.set_key(6, pct)
            node.set_key(7, int(r["count"]))
            node.set_key(8, int(risk["order"]))
            node.setToolTip(1, r["dir"] + "\n（双击打开所在位置）")
            _tm_tip = (f"最早 {self._fmt_time(r.get('first_ts'))}"
                       f"\n最晚 {self._fmt_time(r.get('last_ts'))}")
            node.setToolTip(3, _tm_tip)
            node.setToolTip(4, _tm_tip)
            node.setToolTip(5, f"{engine.human_size(r['size'])}"
                               f"（{int(r['size']):,} 字节）")
            node.setToolTip(6, f"占 {drv} 盘已用空间 {denom_gb:.1f} GB 的 {pct:.2f}%")
            node.setToolTip(8, risk["tip"])
            node.setForeground(3, QColor("#1565c0"))
            node.setForeground(4, QColor("#1565c0"))
            node.setForeground(8, QColor(risk["color"]))
            if risk["order"] >= 3:
                node.setBackground(8, QColor("#fdecea"))
            if pct >= 10:
                node.setForeground(6, QColor("#c62828"))
            elif pct >= 2:
                node.setForeground(6, QColor("#ef6c00"))
            nodes.append(node)          # v6.16：批量插入，不再逐行触发重排
            # v6.16：子行（文件明细）改为「展开时才创建」——折叠状态下看不见，
            # 之前每次重建都提前造好上千个子节点，白白多花近 200ms
            node._group_row = r
            node._children_built = False

        self.today_tree.addTopLevelItems(nodes)     # v6.16：一次插入全部行
        self.today_tree.setSortingEnabled(True)     # 恢复排序，统一只排这一次
        self._apply_sort()

    def _today_item_expanded(self, item):
        """v6.16：子行懒加载——展开某个分组时才创建它的文件明细行。"""
        if getattr(item, "_children_built", True):
            return
        r = getattr(item, "_group_row", None)
        if r is None:
            return
        item._children_built = True
        by_path = {it["path"]: it
                   for it in (getattr(self, "_today_items", None) or [])}
        dinfo = self._cur_drive_info()
        denom = (dinfo["used"] if dinfo else 0) or 0
        drv = getattr(self, "_cur_drive", "")
        risk = (r.get("risk") or guard_today.move_risk(
            r["dir"], r["app"], bool(r.get("is_dir")),
            guard_drives.system_letter()))
        children = []
        names = r.get("paths", [])
        all_paths = r.get("all_paths", [])
        for i, nm in enumerate(names):
            full = all_paths[i] if i < len(all_paths) else r["dir"]
            it = by_path.get(full, {})
            csize = int(it.get("size", 0) or 0)
            cpct = (csize / denom * 100) if denom else 0.0
            cts = guard_today.TodayScanner.display_ts(it) if it else 0
            child = SortItem(
                ["", nm, r["app"],
                 self._fmt_date(cts) if it else "",
                 self._fmt_hm(cts) if it else "",
                 engine.human_size(csize) if it else "",
                 f"{cpct:.1f}%" if cpct >= 0.1 else "",
                 "",
                 risk["text"]])
            child.setFlags(child.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
            child.setForeground(1, QColor("#888"))
            child.setForeground(4, QColor("#888"))
            child.setForeground(8, QColor(risk["color"]))
            child.setData(0, Qt.UserRole,
                          {"path": full,
                           "is_dir": bool(it.get("is_dir", r.get("is_dir")))})
            child.set_key(1, nm.lower())
            child.set_key(2, r["app"])
            child.set_key(3, float(cts or 0))
            child.set_key(4, float(cts or 0))
            child.set_key(5, csize)
            child.set_key(6, cpct)
            child.set_key(7, 0)
            child.set_key(8, int(risk["order"]))
            child.setToolTip(1, full)
            child.setToolTip(8, risk["tip"])
            children.append(child)
        if children:
            item.addChildren(children)

    # ---------- 右键：把选中的软件加入「不准存 C 盘」 ----------
    def _today_menu(self, pos):
        item = self.today_tree.itemAt(pos)
        if item is None:
            return
        data = item.data(0, Qt.UserRole) or {}
        path = data.get("path") or data.get("dir") or ""
        app = (item.text(2) or "").strip()
        if not path and not app:
            return
        menu = QMenu(self)
        act_limit = menu.addAction(f"🚫 禁止「{app or os.path.basename(path)}」存到 C 盘")
        act_open = menu.addAction("📂 打开所在位置")
        menu.addSeparator()
        act_detail = menu.addAction("🔍 查看来源详情（签名 / 进程）")
        act_fix = menu.addAction("✏️ 修正来源应用…")
        act = menu.exec(self.today_tree.viewport().mapToGlobal(pos))
        if act is act_limit:
            self._add_rule_from_item(app, path)
        elif act is act_open:
            self._open_item_location(item)
        elif act is act_detail:
            self._show_attr_detail(item)
        elif act is act_fix:
            self._fix_attribution(item)

    # ---------- v6.14：来源归因核验与手动修正 ----------
    def _show_attr_detail(self, item):
        data = item.data(0, Qt.UserRole) or {}
        path = data.get("path") or data.get("dir") or ""
        if not path:
            return
        d = path if os.path.isdir(path) else os.path.dirname(path)
        self.lbl_today_summary.setText("正在核验来源（数字签名 / 进程关联）…")

        def work():
            try:
                info = guard_attribution.enrich(d)
                info["app"] = guard_today.guess_app(path)
                info["path"] = path
            except Exception as e:
                info = {"__error__": str(e), "dir": d}
            self.attr_detail_done.emit(info)

        threading.Thread(target=work, daemon=True).start()

    def _on_attr_detail(self, info):
        if info.get("__error__"):
            QMessageBox.information(self, APP_NAME,
                                    "来源核验失败：" + str(info["__error__"]))
            return
        txt = (f"当前归因：{info.get('app', '')}\n"
               f"文件：{info.get('path', '')}\n\n"
               + guard_attribution.describe(info))
        QMessageBox.information(self, "来源详情 — " + str(info.get("app", "")), txt)

    def _fix_attribution(self, item):
        data = item.data(0, Qt.UserRole) or {}
        path = data.get("path") or data.get("dir") or ""
        if not path:
            QMessageBox.information(self, APP_NAME, "这一行没有可用的路径。")
            return
        cur = guard_today.guess_app(path)
        kw = guard_attribution.suggest_keyword(path) or \
            os.path.basename(os.path.normpath(path))
        name, ok = QInputDialog.getText(
            self, APP_NAME,
            f"这个目录里的文件属于哪个软件？\n\n当前显示：{cur}\n"
            f"识别关键词：{kw}\n（同目录下所有文件都会按你写的名字显示）")
        if not ok or not str(name).strip():
            return
        guard_attribution.overrides.set(kw, str(name).strip())
        QMessageBox.information(
            self, APP_NAME,
            f"已记下：包含「{kw}」的路径统一显示为「{str(name).strip()}」。\n"
            "已自动重新扫描，列表马上更新。（可在设置里关闭深度识别）")
        self.start_scan()

    def _add_rule_from_item(self, app, path):
        """用选中行的来源应用名 + 路径，快速建一条限制规则。"""
        name = (app or "").strip()
        if not name or name in ("未知来源",):
            name = os.path.basename(os.path.normpath(path)) or ""
        if not name:
            QMessageBox.information(self, APP_NAME, "没能认出这是哪个软件，请到设置页手动添加。")
            return
        kws = guard_rules._auto_keywords(name)
        # 从真实路径里补英文目录关键词（解决「中文名 vs 英文目录」匹配不上）
        for k in guard_rules._keywords_from_sample(path):
            if k not in kws:
                kws.append(k)
        dlg = AddRuleDialog(name, kws, sample_path=path, parent=self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        nm, kw = dlg.values()
        if not nm:
            return
        guard_rules.rules.add(nm, kw, sample_path=path)
        try:
            self._refresh_rules_label()
        except Exception:
            pass
        QMessageBox.information(
            self, APP_NAME,
            f"已添加限制：不允许「{nm}」存到 C 盘。\n\n"
            "以后它再往 C 盘写东西，会先问你，再由你选一个盘搬走。\n"
            "（可在「设置 → 软件存储限制」里随时修改或删除）")

    # ---------- 定位到 C 盘真实位置 ----------
    def _on_today_double_click(self, item, _col):
        self._open_item_location(item)

    def open_selected_location(self):
        item = self.today_tree.currentItem()
        if item is None:
            QMessageBox.information(self, APP_NAME,
                                    "请先在列表里选中一行（父行或子文件都可以）。")
            return
        self._open_item_location(item)

    def _open_item_location(self, item):
        data = item.data(0, Qt.UserRole)
        path, is_dir = None, False
        if isinstance(data, dict) and data.get("path"):
            path, is_dir = data["path"], bool(data.get("is_dir"))
        elif isinstance(data, dict) and data.get("dir"):
            path, is_dir = data["dir"], True
        if not path:
            return
        path = os.path.normpath(path)
        try:
            if is_dir or os.path.isdir(path):
                if not os.path.exists(path):
                    QMessageBox.warning(self, APP_NAME,
                                        f"这个位置已经不在了（可能已被移动或删除）：\n{path}")
                    return
                subprocess.Popen(["explorer", path])
            else:
                if os.path.exists(path):
                    subprocess.Popen(["explorer", "/select," + path])
                else:
                    parent = os.path.dirname(path)
                    if os.path.isdir(parent):
                        subprocess.Popen(["explorer", parent])
                    else:
                        QMessageBox.warning(self, APP_NAME,
                                            f"这个位置已经不在了（可能已被移动或删除）：\n{path}")
        except Exception as e:
            QMessageBox.warning(self, APP_NAME, f"无法打开位置：{e}")

    def _check_all_today(self, on):
        skipped = 0
        for i in range(self.today_tree.topLevelItemCount()):
            it = self.today_tree.topLevelItem(i)
            if on:
                # 「全选」不会替你勾上危险的：系统文件、云盘同步目录一律跳过
                rk = (it.data(0, Qt.UserRole) or {}).get("risk") or {}
                if int(rk.get("order", 0)) >= 3:
                    skipped += 1
                    continue
            it.setCheckState(
                0, Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)
        if on and skipped:
            self.lbl_scan_state.setText(
                f"已全选安全项｜自动跳过 {skipped} 组不建议搬动的内容"
                f"（红色标记的那几行），它们需要你自己判断后再手动勾选")

    def move_selected_today(self):
        if not getattr(self, "_today_items", None):
            return
        targets = []
        for i in range(self.today_tree.topLevelItemCount()):
            it = self.today_tree.topLevelItem(i)
            if it.checkState(0) == Qt.CheckState.Checked:
                targets.append(it.data(0, Qt.UserRole))
        if not targets:
            QMessageBox.information(self, APP_NAME, "请先勾选要移动的行（勾选第一列）。")
            return
        dest_root = self.combo_target.currentData()
        if not dest_root:
            QMessageBox.warning(self, APP_NAME, "没有可移动到的目标盘。")
            return

        # ---- 安全兜底：勾选里混着「不建议搬」的，先说清楚再动 ----
        dangerous = [r for r in targets
                     if int((r.get("risk") or {}).get("order", 0)) >= 3]
        if dangerous:
            lines = []
            for r in dangerous[:6]:
                lines.append(f"· {r['dir']}\n　　{(r.get('risk') or {}).get('text','')}")
            more = f"\n…… 还有 {len(dangerous)-6} 组" if len(dangerous) > 6 else ""
            ret = QMessageBox.warning(
                self, APP_NAME,
                f"你勾选的内容里，有 {len(dangerous)} 组是【不建议搬动】的：\n\n"
                + "\n".join(lines) + more +
                "\n\n搬动它们可能导致软件出错、云盘同步中断，甚至系统异常。\n"
                "确定还要继续搬这些吗？（建议先取消勾选，只搬绿色/蓝色的安全项）",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if ret != QMessageBox.StandardButton.Yes:
                return

        ok = bridge.ask(APP_NAME,
                        f"把选中的 {len(targets)} 组内容移动到：{dest_root} ？\n\n"
                        "采用「先复制、成功后删源」，失败项原地保留。\n"
                        + ("搬好后会在原位置留一块「门牌」指向新家，软件路径不变、正常使用。"
                           if self.guard.config.get("搬家后原位置留链接", False)
                           else "搬好后 C 盘原位置清空、不再保留。"),
                        "yesno", "question")
        if ok != IDYES:
            return

        self.btn_scan.setEnabled(False)
        self.lbl_scan_state.setText("正在移动…")

        def work():
            import guard_wizard
            moved_files, freed, failed, msgs = 0, 0, 0, []
            for r in targets:
                if r.get("is_dir"):
                    src = Path(r["dir"])
                    if not src.exists():
                        continue
                    dst = Path(dest_root) / "已迁移" / src.name
                    try:
                        dst.parent.mkdir(parents=True, exist_ok=True)
                    except OSError:
                        failed += 1
                        continue
                    res = guard_wizard.migrate_app_dir(
                        src, dst,
                        keep_link=bool(self.guard.config.get("搬家后原位置留链接", False)))
                    if res.get("ok"):
                        msgs.append(f"目录已搬：{src.name} → {dst}")
                    else:
                        failed += 1
                        msgs.append(f"目录搬移失败：{src.name}（{res.get('stage','')}）")
                    continue
                # 文件组：逐个先复制后删源
                for fp in r.get("all_paths", []):
                    f = Path(fp)
                    if not f.exists():
                        continue
                    try:
                        sz = f.stat().st_size
                    except OSError:
                        continue
                    dest = self.guard.move_file(f, dest_root)
                    if dest:
                        moved_files += 1
                        freed += sz
                        self.guard.log("今日新增", f.name, sz,
                                       f"一键移动到{Path(dest_root).anchor}", dest)
                    else:
                        failed += 1
            self.move_done.emit(moved_files, freed, failed,
                                "\n".join(msgs[:6]), dest_root)

        self._mv_thread = threading.Thread(target=work, daemon=True)
        self._mv_thread.start()

    def _after_move(self, moved, freed, failed, msgs, dest_root):
        self.btn_scan.setEnabled(True)
        self.lbl_scan_state.setText(f"移动完成：{moved} 个文件 / 释放 {engine.human_size(freed)}")
        src_txt = getattr(self, "_cur_drive", "") + " 盘"
        msg = f"已移动 {moved} 个文件到 {dest_root}\n{src_txt}腾出 {engine.human_size(freed)}"
        if failed:
            msg += f"\n{failed} 项失败（多半被占用），原样保留。"
        if msgs:
            msg += "\n\n" + "\n".join(msgs[:6])
        QMessageBox.information(self, APP_NAME, msg)
        self._refresh_home()
        self.start_scan()

    def _auto_refresh(self):
        # v6.16：按「当前在哪一页」分流刷新。
        # 之前不管用户在哪页，每 60 秒都把概况 + 自检 + 今日表格全刷一遍，
        # 全在 UI 线程上，合计 0.5 秒左右——正好撞上用户点侧栏切换，
        # 就是「切页面非常卡」的主因。现在只刷看得见的部分，
        # 看不见的部分等 _goto_page 进页时再刷。
        cur = getattr(self, "_cur_page", "overview")
        if cur == "overview":
            self._refresh_home()
            self._sc_tick = getattr(self, "_sc_tick", 0) + 1
            if self._sc_tick % 5 == 1:      # 自检信息变化慢，5 分钟刷一次足够
                self.refresh_selfcheck()
        elif cur == "today":
            # 切到别的盘时不要自动重刷列表，免得把用户正在看的结果冲掉
            if getattr(self, "_cur_drive", None) not in \
                    (None, guard_drives.system_letter()):
                return
            try:
                self._reload_drive_if_changed()
                data = self.scanner.load()
                if data.get("items") and not (self.scan_thread and
                                              self.scan_thread.is_alive()):
                    # v6.13：数据指纹没变就不重建（原来每 60 秒无脑重刷大表）
                    fp = (data.get("day"), len(data.get("items") or []),
                          data.get("total_size"), data.get("ts"))
                    if fp != getattr(self, "_today_fp", None):
                        self._today_fp = fp
                        self._fill_today(data["items"])
            except Exception:
                pass

    def _reload_drive_if_changed(self):
        """磁盘增减（插拔 U 盘）时刷新下拉，保持当前选择不变。"""
        try:
            now = [d["letter"] for d in guard_drives.list_drives()]
        except Exception:
            return
        if now != [d["letter"] for d in getattr(self, "_drive_infos", [])]:
            self._reload_drive_combo()

    # ---------- 日志清理 ----------
    def _clean_cfg(self):
        """自动清理配置（存在 config.json 的「自动清理」里，缺项用默认值补）。"""
        cfg = dict(guard_cleaner.DEFAULT_CFG)
        try:
            cfg.update(self.guard.config.get("自动清理") or {})
        except Exception:
            pass
        return cfg

    def _build_clean_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        lay.addLayout(self._page_head("日志清理", "偷偷长大的日志与临时文件，该删就删"))
        cfg = self._clean_cfg()

        tip = QLabel(
            "软件日志、崩溃记录、临时文件会一直偷偷长大，这是「什么都没干 C 盘也在变少」的主因。\n"
            "这类东西不该搬走 —— 直接删掉最合理。下面只列「多天没动过」或「大到离谱」的，"
            "正在被写入的文件一律跳过。")
        tip.setStyleSheet("color:#555; font-size:12px;")
        tip.setWordWrap(True)
        lay.addWidget(tip)

        top = QHBoxLayout()
        self.b_clean_scan = QPushButton("🔍 立即扫描")
        self.b_clean_scan.setMinimumHeight(34)
        self.b_clean_scan.clicked.connect(self._start_clean_scan)
        b_clean = QPushButton("🧹 清理勾选的内容")
        b_clean.setMinimumHeight(34)
        b_clean.setStyleSheet("background:#2f7d32; color:white; font-weight:bold;")
        b_clean.clicked.connect(self._clean_selected)
        b_dry = QPushButton("🧪 模拟运行（先列清单）")
        b_dry.setMinimumHeight(34)
        b_dry.setToolTip("只读预览：列出准备删除的每个文件和预计释放量，"
                         "你点确认之后才会真正删除")
        b_dry.clicked.connect(self._simulate_clean)
        b_all = QPushButton("全选")
        b_all.clicked.connect(lambda: self._check_all_clean(True))
        b_none = QPushButton("全不选")
        b_none.clicked.connect(lambda: self._check_all_clean(False))
        for b in (self.b_clean_scan, b_clean, b_dry, b_all, b_none):
            top.addWidget(b)
        top.addStretch(1)
        lay.addLayout(top)

        # ---- 列表 ----
        # 固定列宽合计 526，第 1 列（所在位置）随窗口宽度弹性伸缩
        self.clean_tree = _ElasticTree(elastic_col=1, fixed_sum=526)
        self.clean_tree.setColumnCount(6)
        self.clean_tree.setHeaderLabels(
            ["选择", "所在位置 / 文件", "类型", "大小", "最后写入", "为什么可以清"])
        self.clean_tree.setColumnWidth(1, 240)
        self.clean_tree.setRootIsDecorated(True)
        self.clean_tree.setAlternatingRowColors(True)
        self.clean_tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.clean_tree.setSortingEnabled(True)
        self.clean_tree.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.clean_tree.header().setMinimumSectionSize(36)
        self.clean_tree.setColumnWidth(0, 46)
        self.clean_tree.setColumnWidth(2, 76)
        self.clean_tree.setColumnWidth(3, 84)
        self.clean_tree.setColumnWidth(4, 130)
        self.clean_tree.setColumnWidth(5, 190)
        self.clean_tree.header().setToolTip("点表头可以排序：大小 / 最后写入时间 / 类型")
        self.clean_tree.itemDoubleClicked.connect(
            lambda item, _col: self._open_item_location(item))
        lay.addWidget(self.clean_tree, 1)

        self.lbl_clean = QLabel("点「立即扫描」看看能清出多少空间。")
        self.lbl_clean.setStyleSheet("color:#333; font-size:12px;")
        self.lbl_clean.setWordWrap(True)
        lay.addWidget(self.lbl_clean)

        # ---- 自动清理设置 ----
        g = QGroupBox("⚙️ 自动清理设置")
        gl = QGridLayout(g)
        self.cb_clean_on = QCheckBox("开启自动清理（到点自动扫一遍、按下面的条件清）")
        self.cb_clean_on.setChecked(bool(cfg.get("启用")))
        self.cb_clean_on.setToolTip(
            "默认关闭。开启后，每隔设定的天数自动跑一次；\n"
            "如果可清的量太小就不打扰你；清理前可以选择先问你一次。")
        gl.addWidget(self.cb_clean_on, 0, 0, 1, 2)

        self.sp_clean = {}
        for i, (key, label, lo, hi) in enumerate((
                ("日志保留天数", "超过多少天没动过就可以清", 1, 365),
                ("超大日志MB", "单个文件大到多少 MB 就可以清", 5, 5000),
                ("自动周期天", "每隔多少天自动清理一次", 1, 90),
                ("最小清理量MB", "可清量少于多少 MB 就不打扰", 0, 2000)), start=1):
            sp = QSpinBox()
            sp.setRange(lo, hi)
            sp.setValue(int(cfg.get(key, lo)))
            self.sp_clean[key] = sp
            gl.addWidget(QLabel(label), i, 0)
            gl.addWidget(sp, i, 1)

        r = 5
        self.cb_clean_ask = QCheckBox("自动清理前先问我一次（推荐）")
        self.cb_clean_ask.setChecked(bool(cfg.get("清理前询问", True)))
        self.cb_clean_crash = QCheckBox("清理崩溃记录（.dmp，软件崩溃时生成的）")
        self.cb_clean_crash.setChecked(bool(cfg.get("清崩溃转储", True)))
        self.cb_clean_temp = QCheckBox("清理临时文件夹里的旧文件（Temp）")
        self.cb_clean_temp.setChecked(bool(cfg.get("清临时文件", True)))
        gl.addWidget(self.cb_clean_ask, r, 0, 1, 2)
        gl.addWidget(self.cb_clean_crash, r + 1, 0, 1, 2)
        gl.addWidget(self.cb_clean_temp, r + 2, 0, 1, 2)

        # ---- v6.14：模拟运行 + 文件类型 / 目录白名单 / 累计上限 ----
        self.cb_clean_dry = QCheckBox("模拟运行（只列清单和预计释放量，确认前不删除）")
        self.cb_clean_dry.setChecked(bool(cfg.get("模拟运行", False)))
        gl.addWidget(self.cb_clean_dry, r + 3, 0, 1, 2)

        self.le_clean_types = QLineEdit(
            ", ".join(str(x) for x in (cfg.get("允许文件类型") or [])))
        self.le_clean_types.setPlaceholderText("留空 = 三类都清；例：.log, .dmp")
        self.le_clean_types.setToolTip("只清这些扩展名；留空则日志 / 崩溃转储 / 临时文件都清")
        gl.addWidget(QLabel("只清这些类型（逗号分隔）"), r + 4, 0)
        gl.addWidget(self.le_clean_types, r + 4, 1)

        self.le_clean_wl = QLineEdit(
            "; ".join(str(x) for x in (cfg.get("目录白名单") or [])))
        self.le_clean_wl.setPlaceholderText("永不清理的目录，分号分隔")
        self.le_clean_wl.setToolTip("这些目录及其子目录一律不碰，优先级最高")
        gl.addWidget(QLabel("目录白名单（分号分隔）"), r + 5, 0)
        gl.addWidget(self.le_clean_wl, r + 5, 1)

        self.sp_clean_cap = QSpinBox()
        self.sp_clean_cap.setRange(0, 100000)
        self.sp_clean_cap.setValue(int(cfg.get("单次上限MB", 0) or 0))
        self.sp_clean_cap.setToolTip(
            "0 = 不限；单次累计清理量到顶就停，避免连续处理海量小文件")
        gl.addWidget(QLabel("单次累计上限 MB（0=不限）"), r + 6, 0)
        gl.addWidget(self.sp_clean_cap, r + 6, 1)

        b_save = QPushButton("💾 保存自动清理设置")
        b_save.setMinimumHeight(32)
        b_save.clicked.connect(self._save_clean_settings)
        gl.addWidget(b_save, r + 7, 0, 1, 2)
        lay.addWidget(g)

        st = guard_cleaner.load_state()
        last = st.get("上次清理") or 0
        self.lbl_clean_last = QLabel(
            "上次清理：" + (self._fmt_time(last) if last else "还没有清理过"))
        self.lbl_clean_last.setStyleSheet("color:#666; font-size:12px;")
        lay.addWidget(self.lbl_clean_last)

        self.clean_rows = []
        return w

    # ============================================================
    # 系统缓存清理（v6.20 新增）
    # ============================================================
    def _build_sysclean_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        lay.addLayout(self._page_head(
            "系统缓存", "纯缓存该删就删，系统级只列清单、引导你用 Windows 自带工具"))

        tip = QLabel(
            "浏览器缓存、缩略图、开发工具缓存、崩溃转储……这些删了会自动重建 / 重新下载，\n"
            "是「轻清理」最肥的一块。下面可勾选清理；Windows 更新缓存、传递优化、Windows.old\n"
            "这类系统级缓存，本软件只列清单、绝不代删 —— 引导你用 Windows 自带的磁盘清理 / 存储感知处理。")
        tip.setStyleSheet("color:#555; font-size:12px;")
        tip.setWordWrap(True)
        lay.addWidget(tip)

        # ---- 用户级：可勾选清理 ----
        lay.addWidget(self._sysclean_section_label("可勾选清理（删了会自动重建 / 重新下载）"))
        top = QHBoxLayout()
        self.b_sysclean_scan = QPushButton("🔍 立即扫描")
        self.b_sysclean_scan.setMinimumHeight(34)
        self.b_sysclean_scan.clicked.connect(self._start_sysclean_scan)
        self.b_sysclean_sim = QPushButton("🧪 模拟运行（先列清单）")
        self.b_sysclean_sim.setMinimumHeight(34)
        self.b_sysclean_sim.setToolTip("只读预览：列出准备清理的每一项与预计释放量，点确认后才会真正删除")
        self.b_sysclean_sim.clicked.connect(self._sysclean_simulate)
        self.b_sysclean_clean = QPushButton("🧹 清理勾选的内容")
        self.b_sysclean_clean.setMinimumHeight(34)
        self.b_sysclean_clean.setStyleSheet("background:#2f7d32; color:white; font-weight:bold;")
        self.b_sysclean_clean.clicked.connect(self._sysclean_clean)
        b_all = QPushButton("全选")
        b_all.clicked.connect(lambda: self._sysclean_check_all(True))
        b_none = QPushButton("全不选")
        b_none.clicked.connect(lambda: self._sysclean_check_all(False))
        for b in (self.b_sysclean_scan, self.b_sysclean_sim, self.b_sysclean_clean,
                  b_all, b_none):
            top.addWidget(b)
        top.addStretch(1)
        lay.addLayout(top)

        self.sysclean_tree = QTreeWidget()
        self.sysclean_tree.setColumnCount(4)
        self.sysclean_tree.setHeaderLabels(["选择", "缓存项", "体积", "状态"])
        self.sysclean_tree.setRootIsDecorated(False)
        self.sysclean_tree.setAlternatingRowColors(True)
        self.sysclean_tree.setColumnWidth(0, 46)
        self.sysclean_tree.setColumnWidth(1, 420)
        self.sysclean_tree.setColumnWidth(2, 90)
        self.sysclean_tree.setColumnWidth(3, 150)
        self.sysclean_tree.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.sysclean_tree.itemDoubleClicked.connect(
            lambda item, _col: self._open_item_location(item))
        lay.addWidget(self.sysclean_tree, 1)

        self.lbl_sysclean = QLabel("点「立即扫描」看看有哪些纯缓存可以清。")
        self.lbl_sysclean.setStyleSheet("color:#333; font-size:12px;")
        self.lbl_sysclean.setWordWrap(True)
        lay.addWidget(self.lbl_sysclean)

        # ---- 系统级：只列不删 ----
        lay.addWidget(self._sysclean_section_label("系统级缓存（只列清单，引导处理，绝不代删）"))
        self.sysclean_sys_tree = QTreeWidget()
        self.sysclean_sys_tree.setColumnCount(3)
        self.sysclean_sys_tree.setHeaderLabels(["系统缓存项", "体积", "说明"])
        self.sysclean_sys_tree.setRootIsDecorated(False)
        self.sysclean_sys_tree.setAlternatingRowColors(True)
        self.sysclean_sys_tree.setColumnWidth(0, 260)
        self.sysclean_sys_tree.setColumnWidth(1, 90)
        self.sysclean_sys_tree.header().setStretchLastSection(True)
        self.sysclean_sys_tree.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.sysclean_sys_tree.setMaximumHeight(180)
        lay.addWidget(self.sysclean_sys_tree)

        row = QHBoxLayout()
        b_cleanmgr = QPushButton("🧰 打开磁盘清理（cleanmgr）")
        b_storage = QPushButton("💾 打开存储感知设置")
        b_uninstall = QPushButton("🗑 打开应用卸载（按大小查看）")
        b_cleanmgr.setMinimumHeight(32)
        b_storage.setMinimumHeight(32)
        b_uninstall.setMinimumHeight(32)
        b_cleanmgr.clicked.connect(self._sysclean_open_cleanmgr)
        b_storage.clicked.connect(self._sysclean_open_storage)
        b_uninstall.clicked.connect(self._sysclean_open_uninstall)
        row.addWidget(b_cleanmgr)
        row.addWidget(b_storage)
        row.addWidget(b_uninstall)
        row.addStretch(1)
        lay.addLayout(row)

        self.sysclean_rows = {"user": [], "system": [], "guide": [], "total": 0}
        return w

    def _sysclean_section_label(self, text):
        lab = QLabel(text)
        lab.setStyleSheet("font-weight:600; font-size:13px; color:#333;")
        return lab

    def _start_sysclean_scan(self):
        if getattr(self, "_sysclean_scanning", False):
            return
        self._sysclean_scanning = True
        self.b_sysclean_scan.setEnabled(False)
        self.b_sysclean_scan.setText("🔍 扫描中…")
        self.lbl_sysclean.setText("正在扫描纯缓存与系统级缓存，请稍等几秒…")

        def work():
            try:
                res = guard_sysclean.scan(min_mb=20.0)
            except Exception as e:
                res = {"user": [], "system": [], "guide": [], "total": 0,
                       "error": str(e)}
            self.sysclean_scan_done.emit(res)

        threading.Thread(target=work, daemon=True).start()

    def _on_sysclean_scan_done(self, res):
        self._sysclean_scanning = False
        self.b_sysclean_scan.setEnabled(True)
        self.b_sysclean_scan.setText("🔍 立即扫描")
        self.sysclean_rows = res
        self._fill_sysclean(res)

    def _fill_sysclean(self, res):
        self.sysclean_tree.setUpdatesEnabled(False)
        self.sysclean_sys_tree.setUpdatesEnabled(False)
        try:
            self.sysclean_tree.clear()
            self.sysclean_sys_tree.clear()
            if res.get("error"):
                self.lbl_sysclean.setText("扫描失败：" + str(res["error"]))
                return
            for u in res.get("user", []):
                busy = u.get("busy") or []
                status = (f"⚠️ {','.join(busy)} 运行中，先退出" if busy else "可清理")
                note = u.get("note", "")
                it = QTreeWidgetItem(["", f"{u['name']}　—　{note}",
                                      engine.human_size(u["size"]), status])
                it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                it.setCheckState(0, Qt.CheckState.Unchecked)
                it.setData(0, Qt.UserRole, u)
                it.setToolTip(1, u["path"] + "\n（双击打开这个位置）")
                if busy:
                    it.setForeground(3, QColor("#b26a00"))
                else:
                    it.setForeground(2, QColor("#c62828"))
                self.sysclean_tree.addTopLevelItem(it)
            for s in res.get("system", []):
                it = QTreeWidgetItem([s["name"], engine.human_size(s["size"]),
                                      s.get("note", "")])
                it.setToolTip(0, s["path"])
                self.sysclean_sys_tree.addTopLevelItem(it)
            for g in res.get("guide", []):
                it = QTreeWidgetItem([g["name"],
                                      engine.human_size(g["size"]) if g.get("size") else "—",
                                      g.get("note", "")])
                self.sysclean_sys_tree.addTopLevelItem(it)
            total = res.get("total", 0)
            n_user = len(res.get("user", []))
            self.lbl_sysclean.setText(
                f"扫描完成：{n_user} 项纯缓存可清，共可释放约 "
                f"{engine.human_size(total)}；系统级 {len(res.get('system', [])) + len(res.get('guide', []))} 项只列清单。")
        finally:
            self.sysclean_tree.setUpdatesEnabled(True)
            self.sysclean_sys_tree.setUpdatesEnabled(True)

    def _sysclean_check_all(self, on):
        for i in range(self.sysclean_tree.topLevelItemCount()):
            it = self.sysclean_tree.topLevelItem(i)
            # 占用中的项不可勾选，避免误清正在使用的缓存
            if (it.data(0, Qt.UserRole) or {}).get("busy"):
                continue
            it.setCheckState(0, Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)

    def _sysclean_selected(self):
        out = []
        for i in range(self.sysclean_tree.topLevelItemCount()):
            it = self.sysclean_tree.topLevelItem(i)
            if it.checkState(0) == Qt.CheckState.Checked:
                out.append(it.data(0, Qt.UserRole) or {})
        return out

    def _sysclean_simulate(self):
        sel = self._sysclean_selected()
        if not sel:
            QMessageBox.information(self, APP_NAME, "先勾选要清理的缓存项（或点「全选」）。")
            return
        res = guard_sysclean.clean(sel, dry_run=True)
        lines = [f"将清理 {len(res['ok'])} 项，预计释放 "
                 f"{engine.human_size(res['freed'])}："]
        for e in res["ok"]:
            lines.append(f"  · {e['name']} — {e['detail']}")
        if res["fail"]:
            lines.append("")
            lines.append("以下不会被清理（系统级 / 异常）：")
            for e in res["fail"]:
                lines.append(f"  · {e['name']} — {e['detail']}")
        QMessageBox.information(self, APP_NAME + " — 模拟运行（未删除任何东西）",
                                "\n".join(lines))

    def _sysclean_clean(self):
        sel = self._sysclean_selected()
        if not sel:
            QMessageBox.information(self, APP_NAME, "先勾选要清理的缓存项（或点「全选」）。")
            return
        n = len(sel)
        total = sum(x.get("size", 0) for x in sel)
        r = bridge.ask(
            APP_NAME,
            f"确定清理 {n} 项纯缓存、释放约 {engine.human_size(total)} 吗？\n\n"
            "· 删除后会自动重建 / 重新下载，不影响你的账号和数据\n"
            "· 正在被软件占用的会自动跳过\n"
            "· 这是永久删除，不进回收站",
            "yesno", "warning")
        if r != IDYES:
            return
        res = guard_sysclean.clean(sel)
        freed = res["freed"]
        skipped = res["skipped"]
        msg = (f"清理完成：释放 {engine.human_size(freed)}。\n"
               f"删除 {res['removed']} 个文件，跳过 {skipped} 项（占用中）。")
        if res["fail"]:
            msg += "\n\n未能清理：\n" + "\n".join(
                f"  · {e['name']} — {e['detail']}" for e in res["fail"])
        QMessageBox.information(self, APP_NAME + " — 清理完成", msg)
        self._start_sysclean_scan()

    def _sysclean_open_cleanmgr(self):
        try:
            subprocess.Popen(["cleanmgr"], shell=False)
        except Exception:
            QMessageBox.information(self, APP_NAME, "无法打开磁盘清理，请在开始菜单搜索「磁盘清理」。")

    def _sysclean_open_storage(self):
        try:
            os.startfile("ms-settings:storagesense")
        except Exception:
            QMessageBox.information(self, APP_NAME, "无法打开设置，请手动进入「设置 → 系统 → 存储」。")

    def _sysclean_open_uninstall(self):
        try:
            os.startfile("appwiz.cpl")
        except Exception:
            QMessageBox.information(self, APP_NAME, "无法打开卸载面板，请手动进入「控制面板 → 程序和功能」。")

    def _check_all_clean(self, on):
        for i in range(self.clean_tree.topLevelItemCount()):
            self.clean_tree.topLevelItem(i).setCheckState(
                0, Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)

    def _start_clean_scan(self):
        if getattr(self, "_clean_scanning", False):
            return
        self._clean_scanning = True
        self.b_clean_scan.setEnabled(False)
        self.b_clean_scan.setText("🔍 扫描中…")
        self.lbl_clean.setText("正在扫描日志与临时文件，请稍等几秒…")
        cfg = self._clean_cfg()

        def work():
            try:
                res = guard_cleaner.scan(
                    cfg,
                    progress_cb=lambda n, cur:
                        self.clean_scan_progress.emit(n, cur))
            except Exception as e:
                res = {"items": [], "total": 0, "scanned": 0, "elapsed": 0,
                       "skipped_active": 0, "truncated": False, "error": str(e)}
            self.clean_scan_done.emit(res)

        threading.Thread(target=work, daemon=True).start()

    def _on_clean_scan_progress(self, n, cur):
        # v6.13：扫描中给出实时进度（引擎已按 100ms 节流，不卡界面）
        cur = str(cur or "")
        if len(cur) > 60:
            cur = cur[:28] + " … " + cur[-28:]
        self.lbl_clean.setText(f"高速扫描中… 已检查 {n} 个文件 | {cur}")

    def _on_clean_scan_done(self, res):
        self._clean_scanning = False
        self.b_clean_scan.setEnabled(True)
        self.b_clean_scan.setText("🔍 立即扫描")
        self._clean_last_items = res.get("items", []) or []
        self.clean_rows = guard_cleaner.aggregate(self._clean_last_items)
        self._fill_clean(res)

    def _fill_clean(self, res):
        # v6.13：重建期间暂停重绘，防止大表卡界面
        self.clean_tree.setUpdatesEnabled(False)
        try:
            self._fill_clean_impl(res)
        finally:
            self.clean_tree.setUpdatesEnabled(True)
            self.clean_tree.update()

    def _fill_clean_impl(self, res):
        self.clean_tree.setSortingEnabled(False)
        self.clean_tree.clear()
        total = res.get("total", 0)
        for g in self.clean_rows:
            note = f"{g['count']} 个文件可以清"
            if g.get("active"):
                note += "（部分正在被写入，建议先退出对应软件）"
            node = SortItem(["", g["dir"], g["cat_text"],
                             engine.human_size(g["size"]),
                             self._fmt_time(g["last_ts"]),
                             note])
            node.setFlags(node.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            node.setCheckState(0, Qt.CheckState.Unchecked)
            node.setData(0, Qt.UserRole, g)
            node.set_key(1, g["dir"].lower())
            node.set_key(2, g["cat_text"])
            node.set_key(3, int(g["size"]))
            node.set_key(4, float(g["last_ts"]))
            node.set_key(5, int(g["count"]))
            node.setToolTip(1, g["dir"] + "\n（双击打开这个位置）")
            node.setForeground(3, QColor("#c62828") if g["size"] >= 200 * 1024 * 1024
                               else QColor("#333"))
            if g.get("active"):
                node.setForeground(5, QColor("#b26a00"))
                node.setToolTip(5, "这里面有文件正在被软件写入。\n"
                                   "直接删多半删不掉（软件占用中），\n"
                                   "建议先退出对应软件再来清理。")
            for it in g["items"][:40]:
                nm = os.path.basename(it["path"])
                child = SortItem(["", nm, it["cat"],
                                  engine.human_size(it["size"]),
                                  self._fmt_time(it["mtime"]),
                                  it["reason"]])
                child.setFlags(child.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
                child.setForeground(1, QColor("#888"))
                child.setData(0, Qt.UserRole, {"path": it["path"]})
                child.set_key(1, nm.lower())
                child.set_key(2, it["cat"])
                child.set_key(3, int(it["size"]))
                child.set_key(4, float(it["mtime"]))
                child.set_key(5, it["reason"])
                child.setToolTip(1, it["path"])
                node.addChild(child)
            if g["count"] > 40:
                more = SortItem(["", f"…还有 {g['count'] - 40} 个文件", "", "", "", ""])
                more.setFlags(more.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
                more.setForeground(1, QColor("#999"))
                node.addChild(more)
            self.clean_tree.addTopLevelItem(node)
        self.clean_tree.setSortingEnabled(True)
        self.clean_tree.sortItems(3, Qt.SortOrder.DescendingOrder)

        n_groups = len(self.clean_rows)
        n_files = res.get("items") and len(res["items"]) or 0
        extra = ""
        if res.get("skipped_active"):
            extra += (f"；其中 {res['skipped_active']} 个还在被软件写入"
                      f"（约 {engine.human_size(total - res.get('total_safe', total))}），"
                      f"不会自动删，建议退出对应软件后再清")
        if res.get("truncated"):
            extra += "（条目过多，只显示了一部分）"
        if total <= 0:
            self.lbl_clean.setText(
                f"扫了 {res.get('scanned', 0)} 个文件（{res.get('elapsed', 0):.1f} 秒），"
                f"暂时没有该清的东西{extra}。C 盘很干净 👍")
        else:
            self.lbl_clean.setText(
                f"扫了 {res.get('scanned', 0)} 个文件（{res.get('elapsed', 0):.1f} 秒）："
                f"找到 {n_files} 个可清文件 / 共 {engine.human_size(total)}，"
                f"分在 {n_groups} 个位置{extra}。\n"
                "勾选要清的位置，然后点「清理勾选的内容」。日志删掉不会影响软件运行。")

    def _selected_clean_items(self):
        out = []
        for i in range(self.clean_tree.topLevelItemCount()):
            node = self.clean_tree.topLevelItem(i)
            if node.checkState(0) == Qt.CheckState.Checked:
                g = node.data(0, Qt.UserRole)
                if g:
                    out.extend(g.get("items", []))
        return out

    def _simulate_clean(self):
        """v6.14 模拟运行：先列出准备删除的每个文件与预计释放量，确认后才删除。"""
        items = self._selected_clean_items()
        if not items:
            # 没勾选时预览本次扫描到的全部「可安全清理」项
            items = [i for i in (getattr(self, "_clean_last_items", []) or [])
                     if not i.get("active")]
        if not items:
            QMessageBox.information(
                self, APP_NAME,
                "先点「立即扫描」，再勾选要预览的位置；或者直接勾选列表里的行。")
            return
        pv = guard_cleaner.preview(items, limit=300)
        lines = [
            f"准备删除 {pv['count']} 个文件，预计释放 {engine.human_size(pv['total'])}。",
            "",
            "按类型：" + ("、".join(f"{k} {engine.human_size(v)}"
                                  for k, v in pv["by_cat"].items()) or "（无）"),
            "",
            f"下面列出前 {pv['shown']} 个文件（此刻没有删除任何东西）：",
            "",
        ]
        for f in pv["files"]:
            lines.append(f"  · {engine.human_size(f['size']):>10}  {f['path']}")
        if pv["count"] > pv["shown"]:
            lines.append(f"  …还有 {pv['count'] - pv['shown']} 个未列出")
        if pv["skipped_active"]:
            lines.append(f"\n另有 {pv['skipped_active']} 个正在被写入，不会自动删。")

        dlg = QDialog(self)
        dlg.setWindowTitle("模拟运行 — 清理清单预览")
        dlg.resize(780, 470)
        v = QVBoxLayout(dlg)
        te = QTextEdit()
        te.setReadOnly(True)
        te.setPlainText("\n".join(lines))
        v.addWidget(te, 1)
        btns = QHBoxLayout()
        btns.addStretch(1)
        b_cancel = QPushButton("取消（不删除）")
        b_go = QPushButton("✅ 确认执行清理")
        b_go.setStyleSheet("background:#2f7d32; color:white; font-weight:bold;")
        b_cancel.clicked.connect(dlg.reject)
        b_go.clicked.connect(dlg.accept)
        btns.addWidget(b_cancel)
        btns.addWidget(b_go)
        v.addLayout(btns)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._run_clean(items)

    def _clean_selected(self):
        items = self._selected_clean_items()
        if not items:
            QMessageBox.information(self, APP_NAME,
                                    "先勾选要清的位置（点左边的小方框），再点清理。")
            return
        total = sum(i["size"] for i in items)
        n_active = sum(1 for i in items if i.get("active"))
        warn = ""
        if n_active:
            warn = (f"\n\n注意：有 {n_active} 个文件正在被软件写入，可能删不掉。\n"
                    "建议先退出对应的软件再来清理。")
        r = bridge.ask(APP_NAME,
                       f"确定清理这 {len(items)} 个文件吗？共 {engine.human_size(total)}。\n\n"
                       "这些都是日志 / 崩溃记录 / 临时文件，删掉不会影响软件运行，\n"
                       "但删了就找不回来了。" + warn, "okcancel", "warning")
        if r != IDOK:
            return
        self._run_clean(items)

    def _run_clean(self, items):
        def work():
            cap = int(self._clean_cfg().get("单次上限MB", 0) or 0) * 1024 * 1024
            res = guard_cleaner.clean(items, max_bytes=cap)
            msgs = ""
            if res["fail"]:
                msgs = "\n".join(f"{p}（{e}）" for p, e in res["fail"][:5])
            guard_cleaner.mark_cleaned(res["freed"], len(res["ok"]))
            self.clean_done.emit(res["freed"], len(res["ok"]), len(res["fail"]), msgs)
        threading.Thread(target=work, daemon=True).start()

    def _on_clean_done(self, freed, ok_n, fail_n, msgs):
        txt = f"清理完成：删掉 {ok_n} 个文件，腾出 {engine.human_size(freed)}。"
        if fail_n:
            txt += f"\n\n有 {fail_n} 个删不掉（多半是软件正在用，不影响使用）：\n{msgs}"
        QMessageBox.information(self, APP_NAME, txt)
        st = guard_cleaner.load_state()
        self.lbl_clean_last.setText(
            "上次清理：" + (self._fmt_time(st.get("上次清理")) if st.get("上次清理")
                         else "还没有清理过"))
        self._start_clean_scan()
        try:
            self.tray.showMessage(APP_NAME, f"已清理日志，腾出 {engine.human_size(freed)}",
                                  QSystemTrayIcon.MessageIcon.Information, 4000)
        except Exception:
            pass

    def _save_clean_settings(self):
        cfg = self._clean_cfg()
        cfg["启用"] = self.cb_clean_on.isChecked()
        cfg["清理前询问"] = self.cb_clean_ask.isChecked()
        cfg["清崩溃转储"] = self.cb_clean_crash.isChecked()
        cfg["清临时文件"] = self.cb_clean_temp.isChecked()
        # v6.14：模拟运行 / 文件类型 / 目录白名单 / 累计上限
        cfg["模拟运行"] = self.cb_clean_dry.isChecked()
        cfg["允许文件类型"] = [x.strip().lower() for x in
                              re.split(r"[,，;；\s]+", self.le_clean_types.text())
                              if x.strip()]
        cfg["目录白名单"] = [x.strip() for x in
                            re.split(r"[;；]+", self.le_clean_wl.text())
                            if x.strip()]
        cfg["单次上限MB"] = self.sp_clean_cap.value()
        for k, sp in self.sp_clean.items():
            cfg[k] = sp.value()
        self.guard.config["自动清理"] = cfg
        self.guard.save_config()
        QMessageBox.information(
            self, APP_NAME,
            ("自动清理已开启：每隔 %d 天自动跑一次，超过 %d 天没动过、或大于 %d MB 的"
             "日志/临时文件会自动清掉。\n%s\n%s"
             % (int(cfg["自动周期天"]), int(cfg["日志保留天数"]), int(cfg["超大日志MB"]),
                "清理前会先问你一次。" if cfg["清理前询问"] else "到点直接清，不再打扰你。",
                "当前为模拟运行：只列清单、不删除任何文件。"
                if cfg["模拟运行"] else
                ("单次最多清 %d MB。" % int(cfg["单次上限MB"])
                 if int(cfg["单次上限MB"]) else "单次清理量不设上限。"))))

    # ---------- 自动清理调度 ----------
    def _auto_clean_check(self):
        try:
            cfg = self._clean_cfg()
            due, _ = guard_cleaner.due(cfg)
            if not due:
                return
            threading.Thread(target=self._auto_clean_work, args=(cfg,),
                             daemon=True).start()
        except Exception:
            pass

    def _auto_clean_work(self, cfg):
        try:
            res = guard_cleaner.scan(cfg)
            # 自动清理只动「没在被写入」的，正在写的留给用户手动决定
            items = [i for i in res.get("items", []) if not i.get("active")]
            total = sum(i["size"] for i in items)
            if total < int(cfg.get("最小清理量MB", 20)) * 1024 * 1024:
                guard_cleaner.mark_checked()
                return
            # v6.14 模拟运行：只报告清单与预计释放量，绝不删除
            if cfg.get("模拟运行", False):
                guard_cleaner.mark_checked()
                bridge.ask(
                    APP_NAME,
                    f"【模拟运行】没有删除任何文件。\n\n"
                    f"本次找到 {len(items)} 个日志 / 临时文件，"
                    f"预计可释放 {guard_cleaner.human(total)}。\n"
                    "关掉「模拟运行」后才会真正执行清理。",
                    "ok", "info")
                return
            do_it = True
            if cfg.get("清理前询问", True):
                ans = bridge.ask(
                    APP_NAME,
                    f"到了自动清理的时间：找到 {len(items)} 个日志/临时文件，"
                    f"共 {guard_cleaner.human(total)}。\n\n现在清理吗？",
                    "yesno", "question")
                do_it = (ans == IDYES)
            if do_it:
                cap = int(cfg.get("单次上限MB", 0) or 0) * 1024 * 1024
                r = guard_cleaner.clean(items, max_bytes=cap)
                guard_cleaner.mark_cleaned(r["freed"], len(r["ok"]))
                if r["freed"] > 0:
                    self.clean_done.emit(r["freed"], len(r["ok"]), len(r["fail"]), "")
            else:
                guard_cleaner.mark_checked()
        except Exception:
            guard_cleaner.mark_checked()

    # ---------- 守卫记录 ----------
    def _build_log_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        lay.addLayout(self._page_head("守卫记录", "每次询问与决定都留痕，随时可回查"))
        top = QHBoxLayout()
        top.addWidget(QLabel("今天的守卫记录："))
        top.addStretch(1)
        b = QPushButton("刷新")
        b.clicked.connect(self._refresh_log)
        top.addWidget(b)
        b2 = QPushButton("打开日志文件夹")
        b2.clicked.connect(self._open_logdir)
        top.addWidget(b2)
        lay.addLayout(top)
        self.log_tree = QTreeWidget()
        self.log_tree.setColumnCount(6)
        self.log_tree.setHeaderLabels(["时间", "类型", "对象", "大小", "决定", "去向"])
        self.log_tree.header().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.log_tree.header().setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        self.log_tree.setRootIsDecorated(False)
        self.log_tree.setAlternatingRowColors(True)
        # 空状态：没记录时显示插画提示
        self.log_stack = QStackedWidget()
        self.log_stack.addWidget(self.log_tree)
        self.log_empty = GT.EmptyState(
            "今天还没有记录",
            "守卫每次询问你「存不存 C 盘」，以及你的决定，都会出现在这里。")
        self.log_stack.addWidget(self.log_empty)
        lay.addWidget(self.log_stack, 1)
        self._refresh_log()
        return w

    def _refresh_log(self):
        self.log_tree.clear()
        p = engine.LOG_DIR / f"守卫记录_{datetime.date.today():%Y%m%d}.csv"
        if p.exists():
            try:
                with open(p, newline="", encoding="utf-8-sig") as f:
                    for row in list(csv.reader(f))[-500:][::-1]:
                        if len(row) < 6 or row[0] == "时间":
                            continue
                        QTreeWidgetItem(row[:6], self.log_tree)
            except Exception:
                pass
        if hasattr(self, "log_stack"):
            self.log_stack.setCurrentIndex(
                0 if self.log_tree.topLevelItemCount() else 1)

    # ---------- 隔离区 ----------
    def _build_quar_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        lay.addLayout(self._page_head("隔离区", "误删的文件先躺在这里，30 天内随时还原"))
        top = QHBoxLayout()
        self.lbl_quar = QLabel()
        self.lbl_quar.setWordWrap(True)     # 长文本折行，不撑宽页面
        top.addWidget(self.lbl_quar, 1)
        b_restore = QPushButton("↩️ 还原所选到原位置")
        b_restore.clicked.connect(self._quar_restore)
        b_purge = QPushButton("🗑️ 彻底删除所选")
        b_purge.clicked.connect(self._quar_purge)
        b_refresh = QPushButton("刷新")
        b_refresh.clicked.connect(self._refresh_quar)
        for b in (b_restore, b_purge, b_refresh):
            top.addWidget(b)
        lay.addLayout(top)
        self.quar_tree = QTreeWidget()
        self.quar_tree.setColumnCount(4)
        self.quar_tree.setHeaderLabels(["原文件", "大小", "删除时间", "保留至"])
        self.quar_tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.quar_tree.setRootIsDecorated(False)
        self.quar_tree.setAlternatingRowColors(True)
        # 空状态：隔离区为空时显示插画提示
        self.quar_stack = QStackedWidget()
        self.quar_stack.addWidget(self.quar_tree)
        self.quar_empty = GT.EmptyState(
            "隔离区是空的",
            "被删除的文件会先放进这里冷静 30 天，确认不要了才会真正清掉。")
        self.quar_stack.addWidget(self.quar_empty)
        lay.addWidget(self.quar_stack, 1)
        self._refresh_quar()
        return w

    def _refresh_quar(self):
        self.quar_tree.clear()
        rows = self.guard.quar.list()
        self.lbl_quar.setText(
            f"隔离区（删除保护）：{len(rows)} 项 / "
            f"{engine.human_size(self.guard.quar.total_size())}，"
            f"保留 {int(self.guard.config.get('隔离区保留天数', 30))} 天后自动清理")
        for e in rows:
            t1 = datetime.datetime.fromtimestamp(e.get("deleted", 0)).strftime("%m-%d %H:%M")
            t2 = datetime.datetime.fromtimestamp(
                e.get("taken", 0) + self.guard.quar.retention_days * 86400).strftime("%Y-%m-%d")
            node = QTreeWidgetItem([e["orig"], engine.human_size(e.get("size", 0)), t1, t2])
            node.setData(0, Qt.UserRole, e["id"])
            self.quar_tree.addTopLevelItem(node)
        if hasattr(self, "quar_stack"):
            self.quar_stack.setCurrentIndex(
                0 if self.quar_tree.topLevelItemCount() else 1)

    def _cur_quar_id(self):
        it = self.quar_tree.currentItem()
        return it.data(0, Qt.UserRole) if it else None

    def _quar_restore(self):
        qid = self._cur_quar_id()
        if not qid:
            return
        dest = self.guard.quar.restore(qid)
        QMessageBox.information(self, APP_NAME,
                                f"已还原到：\n{dest}" if dest else "还原失败（文件可能已不在隔离区）。")
        self._refresh_quar()

    def _quar_purge(self):
        qid = self._cur_quar_id()
        if not qid:
            return
        r = bridge.ask(APP_NAME, "彻底删除后无法恢复，确定吗？", "okcancel", "warning")
        if r == IDOK:
            self.guard.quar.purge(qid)
            self._refresh_quar()

    # ---------- 软件迁移向导（v6.14 新增）----------
    def _build_migrate_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        lay.addLayout(self._page_head(
            "软件迁移", "整个软件目录搬到别的盘，快捷方式 / 注册表 / 服务引用一起处理"))

        tip = QLabel(
            "有些软件搬走目录后会打不开，因为原来的路径被写死在快捷方式、注册表或 Windows 服务里。\n"
            "最安全的做法是先用软件自带的「迁移 / 移动」功能（设置 → 应用 → 移动）；找不到时再用这个向导，\n"
            "它按「复制 → 校验 → 改引用 → 原位留链接」的顺序搬，任一步失败都会自动还原。\n"
            "服务型软件先给风险等级，程序不会擅自修改服务。")
        tip.setStyleSheet("color:#555; font-size:12px;")
        tip.setWordWrap(True)
        lay.addWidget(tip)

        top = QHBoxLayout()
        self.b_mig_refresh = QPushButton("🔄 刷新软件列表")
        self.b_mig_plan = QPushButton("🧪 生成迁移计划（模拟运行）")
        self.b_mig_apply = QPushButton("▶️ 执行迁移")
        self.b_mig_apply.setStyleSheet("background:#2f7d32; color:white; font-weight:bold;")
        self.b_mig_undo = QPushButton("↩️ 撤销一次迁移")
        for b in (self.b_mig_refresh, self.b_mig_plan, self.b_mig_apply,
                  self.b_mig_undo):
            b.setMinimumHeight(34)
            top.addWidget(b)
        top.addStretch(1)
        lay.addLayout(top)

        row = QHBoxLayout()
        row.addWidget(QLabel("搬到："))
        self.combo_mig_drive = QComboBox()
        self.combo_mig_drive.setMinimumWidth(260)
        row.addWidget(self.combo_mig_drive)
        self.cb_mig_link = QCheckBox("原位置留透明链接（推荐，软件照常按老路径用）")
        self.cb_mig_link.setChecked(True)
        row.addWidget(self.cb_mig_link)
        row.addStretch(1)
        lay.addLayout(row)
        self._mig_reload_drives()

        self.mig_tree = QTreeWidget()
        self.mig_tree.setColumnCount(4)
        self.mig_tree.setHeaderLabels(["软件名称", "安装位置", "体积", "来源"])
        self.mig_tree.setRootIsDecorated(False)
        self.mig_tree.setAlternatingRowColors(True)
        self.mig_tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.mig_tree.setColumnWidth(0, 170)
        self.mig_tree.setColumnWidth(1, 380)
        self.mig_tree.setColumnWidth(2, 90)
        self.mig_tree.setColumnWidth(3, 110)
        self.mig_tree.header().setStretchLastSection(True)
        self.mig_tree.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        lay.addWidget(self.mig_tree, 1)

        self.mig_plan_view = QTextEdit()
        self.mig_plan_view.setReadOnly(True)
        self.mig_plan_view.setMinimumHeight(160)
        self.mig_plan_view.setPlaceholderText(
            "选中一个软件、选好目标盘，点「生成迁移计划」——这里会列出风险等级、"
            "要改哪些快捷方式 / 注册表，以及服务型软件的处理建议。")
        lay.addWidget(self.mig_plan_view)

        self.lbl_mig_state = QLabel("点「刷新软件列表」开始。")
        self.lbl_mig_state.setWordWrap(True)
        self.lbl_mig_state.setStyleSheet("color:#333; font-size:12px;")
        lay.addWidget(self.lbl_mig_state)

        self.b_mig_refresh.clicked.connect(self._mig_refresh_apps)
        self.b_mig_plan.clicked.connect(self._mig_make_plan)
        self.b_mig_apply.clicked.connect(self._mig_do_apply)
        self.b_mig_undo.clicked.connect(self._mig_do_undo)
        self.b_mig_apply.setEnabled(False)
        self._mig_plan = None
        self._mig_loading = False
        self._mig_busy = False
        return w

    def _mig_reload_drives(self):
        try:
            drives = guard_drives.list_drives()
        except Exception:
            drives = []
        cur = self.combo_mig_drive.currentData()
        self.combo_mig_drive.clear()
        for d in drives:
            self.combo_mig_drive.addItem(
                f"{d['letter']} 盘（剩 {engine.human_size(d['free'])}）", d["root"])
        if cur:
            i = self.combo_mig_drive.findData(cur)
            if i >= 0:
                self.combo_mig_drive.setCurrentIndex(i)

    def _mig_refresh_apps(self):
        if getattr(self, "_mig_loading", False):
            return
        self._mig_loading = True
        self._mig_reload_drives()
        self.b_mig_refresh.setEnabled(False)
        self.lbl_mig_state.setText("正在扫描本机已安装的软件与体积，请稍等…")

        def work():
            try:
                rows = guard_migrate.list_apps()
            except Exception as e:
                rows = {"__error__": str(e)}
            self.migrate_apps_done.emit(rows)

        threading.Thread(target=work, daemon=True).start()

    def _on_migrate_apps(self, rows):
        self._mig_loading = False
        self.b_mig_refresh.setEnabled(True)
        self.mig_tree.clear()
        if isinstance(rows, dict):
            self.lbl_mig_state.setText("扫描失败：" + str(rows.get("__error__", "")))
            return
        for a in rows:
            it = QTreeWidgetItem([a["name"], a["path"],
                                  engine.human_size(a["size"]), a["source"]])
            it.setData(0, Qt.UserRole, a)
            it.setToolTip(1, a["path"])
            self.mig_tree.addTopLevelItem(it)
        self.lbl_mig_state.setText(
            f"找到 {len(rows)} 个可迁移的软件目录。选中一个、选好目标盘，"
            "再点「生成迁移计划」。（列表按体积排序，绿色/便携软件也在里面）")

    def _mig_current(self):
        it = self.mig_tree.currentItem()
        if it is None:
            QMessageBox.information(self, APP_NAME, "先在列表里选中一个软件。")
            return None
        return it.data(0, Qt.UserRole) or {}

    def _mig_make_plan(self):
        if self._mig_busy:
            return
        a = self._mig_current()
        if not a:
            return
        dst = self.combo_mig_drive.currentData()
        if not dst:
            QMessageBox.information(self, APP_NAME, "没有检测到可用的目标盘。")
            return
        if os.path.splitdrive(a["path"])[0].upper() == \
                os.path.splitdrive(str(dst))[0].upper():
            QMessageBox.information(self, APP_NAME,
                                    "目标盘和软件现在所在的是同一块盘，请换一块盘。")
            return
        self._mig_busy = True
        self._mig_plan = None
        self.b_mig_apply.setEnabled(False)
        self.b_mig_plan.setEnabled(False)
        self.mig_plan_view.setPlainText(
            "正在检查快捷方式、注册表和服务引用…（只读检查，不会改动任何东西）")
        self.lbl_mig_state.setText("生成迁移计划中…")
        keep = self.cb_mig_link.isChecked()

        def work():
            try:
                plan = guard_migrate.build_plan(a["path"], dst, keep_link=keep)
            except Exception as e:
                plan = {"__error__": str(e)}
            self.migrate_plan_done.emit(plan)

        threading.Thread(target=work, daemon=True).start()

    def _on_migrate_plan(self, plan):
        self._mig_busy = False
        self.b_mig_plan.setEnabled(True)
        if not isinstance(plan, dict) or plan.get("__error__"):
            self.mig_plan_view.setPlainText("生成计划失败：" +
                                           str(plan.get("__error__", "")))
            self.lbl_mig_state.setText("生成计划失败，未改动任何东西。")
            return
        self._mig_plan = plan
        self.mig_plan_view.setPlainText(guard_migrate.plan_summary(plan))
        lv = plan["risk"]["level"]
        self.lbl_mig_state.setStyleSheet(
            f"color:{plan['risk']['color']}; font-size:12px; font-weight:bold;")
        running = plan.get("running") or []
        extra = (f"　⚠️ 检测到 {len(running)} 个进程正在运行，"
                 "执行迁移时可一键关闭后继续。" if running else "")
        self.lbl_mig_state.setText(
            f"风险等级：{lv}。这只是模拟运行，尚未改动任何文件。"
            + ("　高风险：建议改用「卸载后重装到目标盘」；确要继续请在执行时再次确认。"
               if lv == "高" else "")
            + extra)
        self.b_mig_apply.setEnabled(True)

    def _mig_do_apply(self):
        plan = self._mig_plan
        if not plan:
            QMessageBox.information(self, APP_NAME, "请先生成迁移计划。")
            return
        if plan["risk"]["level"] == "高":
            r = bridge.ask(
                APP_NAME,
                f"「{plan['name']}」被评估为高风险迁移：\n\n"
                + "\n".join("  · " + x for x in plan["risk"]["reasons"][:4])
                + "\n\n继续可能造成软件或服务无法启动。确定仍要执行吗？",
                "yesno", "warning")
            if r != IDYES:
                return
        # v6.18：软件正在运行 → 明确列出进程，让用户一键关闭后继续
        running = plan.get("running") or []
        if running:
            names = "\n".join(
                f"  · {p.get('name', '未知')}（PID {p.get('pid')}）" for p in running)
            r = bridge.ask(
                APP_NAME,
                f"检测到「{plan['name']}」正在运行（{len(running)} 个进程）：\n\n"
                f"{names}\n\n"
                "运行中的软件会占用文件，导致迁移失败。\n"
                "是否先关闭这些进程，再自动继续迁移？\n\n"
                "（请先保存该软件里未保存的工作）",
                "yesno", "warning")
            if r != IDYES:
                return
        r = bridge.ask(
            APP_NAME,
            f"现在开始把「{plan['name']}」搬到\n{plan['dst']} 吗？\n\n"
            f"共 {plan['files']} 个文件 / {engine.human_size(plan['size'])}；\n"
            "会先复制并校验，再更新快捷方式与注册表，最后处理原位置。",
            "okcancel", "warning")
        if r != IDOK:
            return
        self._mig_busy = True
        self.b_mig_apply.setEnabled(False)
        self.lbl_mig_state.setText("正在迁移…（先复制校验，成功后才动源目录）")

        def work():
            def log(msg):
                self.migrate_progress.emit(str(msg))
            try:
                if running:
                    log(f"正在关闭 {len(running)} 个占用进程…")
                    kres = guard_migrate.terminate_processes(running, log=log)
                    if kres.get("failed"):
                        failed = [p for p in running
                                  if p.get("pid") in kres["failed_pids"]]
                        res = {"ok": False, "stage": "软件正在运行",
                               "detail": "、".join(p.get("name", "未知")
                                                    for p in failed),
                               "running": failed}
                    else:
                        res = guard_migrate.apply_plan(plan, log=log)
                else:
                    res = guard_migrate.apply_plan(plan, log=log)
            except Exception as e:
                res = {"ok": False, "stage": "异常", "detail": str(e)}
            self.migrate_apply_done.emit(res)

        threading.Thread(target=work, daemon=True).start()

    def _on_migrate_progress(self, text):
        self.lbl_mig_state.setText("迁移中… " + str(text))

    def _on_migrate_apply(self, res):
        self._mig_busy = False
        self.b_mig_apply.setEnabled(True)
        if res.get("ok"):
            QMessageBox.information(
                self, APP_NAME,
                f"迁移完成：{res['stage']} — {res['detail']}\n\n"
                f"预计释放 {engine.human_size(res.get('freed', 0))}。\n"
                "不满意可以点「↩️ 撤销一次迁移」搬回原位。")
            self.lbl_mig_state.setText(
                f"✅ 迁移完成：{res['detail']}（可撤销）")
            self._mig_plan = None
            self._mig_refresh_apps()
            return
        # v6.18：进程占用未解除 → 保留计划，让用户手动退出后重试，不刷新列表打断
        if res.get("stage") == "软件正在运行":
            running = res.get("running") or []
            names = "\n".join(
                f"  · {p.get('name', '未知')}（PID {p.get('pid')}）" for p in running)
            QMessageBox.warning(
                self, APP_NAME,
                f"仍检测到以下进程正在运行，未能关闭：\n\n{names}\n\n"
                "请手动退出这些软件后，再点「▶️ 执行迁移」重试。\n"
                "（你的数据未被改动）")
            self.lbl_mig_state.setText(
                f"⚠️ 请先退出：{res.get('detail', '')}，再点执行迁移重试")
            return
        QMessageBox.warning(self, APP_NAME,
                            f"迁移没有完成：{res.get('stage', '')}\n\n"
                            f"{res.get('detail', '')}\n\n"
                            "你的数据未被破坏，引用已按原样还原。")
        self.lbl_mig_state.setText(
            f"❌ {res.get('stage', '未完成')}：{res.get('detail', '')}")
        self._mig_plan = None
        self._mig_refresh_apps()

    def _mig_do_undo(self):
        try:
            recs = guard_migrate.load_records()
        except Exception:
            recs = []
        if not recs:
            QMessageBox.information(self, APP_NAME, "还没有可撤销的软件迁移记录。")
            return
        labels = [f"{r['名称']}（{r['时间']}）→ {r['新位置']}" for r in recs]
        pick, ok = QInputDialog.getItem(self, APP_NAME,
                                        "选择要撤销的一次迁移：", labels, 0, False)
        if not ok or not pick or pick not in labels:
            return
        rec = recs[labels.index(pick)]
        if bridge.ask(APP_NAME,
                      f"确定把「{rec['名称']}」搬回\n{rec['原位置']} 吗？\n\n"
                      "快捷方式与注册表引用也会一并还原。",
                      "yesno", "question") != IDYES:
            return
        self.lbl_mig_state.setText("正在撤销迁移…")

        def work():
            try:
                res = guard_migrate.rollback(rec["id"])
            except Exception as e:
                res = {"ok": False, "detail": str(e)}
            self.migrate_rollback_done.emit(res)

        threading.Thread(target=work, daemon=True).start()

    def _on_migrate_rollback(self, res):
        if res.get("ok"):
            QMessageBox.information(self, APP_NAME, res["detail"])
        else:
            QMessageBox.warning(self, APP_NAME,
                                "撤销未完成：" + str(res.get("detail", "")))
        self.lbl_mig_state.setText(
            ("✅ " if res.get("ok") else "❌ ") + str(res.get("detail", "")))
        self._mig_refresh_apps()

    # ---------- 设置 ----------
    def _card_title(self, text, hint="", red=False):
        row = QHBoxLayout()
        t = QLabel(text)
        t.setStyleSheet(
            f"font-weight:700;font-size:{GT.human_font(15)}pt;"
            f"color:{GT.C['red'] if red else GT.C['ink']};")
        row.addWidget(t)
        if hint:
            h = QLabel(hint)
            h.setStyleSheet(
                f"color:{GT.C['ink3']};font-size:{GT.human_font(12)}pt;font-weight:400;")
            row.addWidget(h)
        row.addStretch(1)
        return row

    def _card(self, red=False):
        f = QFrame()
        f.setProperty("card", True)
        if red:
            f.setStyleSheet("QFrame[card='true']{border:1px solid #F2D4D4;}")
        lay = QVBoxLayout(f)
        lay.setContentsMargins(20, 14, 20, 14)
        lay.setSpacing(4)
        return f, lay

    # ========================================================
    # 联动盘（v6.15）
    # ========================================================
    def _build_linkdisk_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)
        cfg = self.guard.config
        lay.addLayout(self._page_head(
            "联动盘", "把这些软件的数据放到别的盘，C 盘只留一个「门牌号」"))

        # ---- 白话解释 ----
        g0, g0l = self._card()
        g0l.addLayout(self._card_title("这是什么", "软件不用重装、不用改设置"))
        for line in guard_linkdisk.benefit_lines():
            lb = QLabel("•   " + line)
            lb.setWordWrap(True)
            lb.setStyleSheet(
                f"color:{GT.C['ink2']};font-size:{GT.human_font(12.5)}pt;")
            g0l.addWidget(lb)
        lay.addWidget(g0)

        # ---- 提醒时机 ----
        g1, g1l = self._card()
        g1l.addLayout(self._card_title("什么时候提醒我", "只在真正值得提醒的时候打扰你"))
        self.cb_link_on = QCheckBox(
            "第一次打开某个软件、或它在 C 盘的数据超过阈值时，问我要不要建联动盘")
        self.cb_link_on.setChecked(bool(cfg.get("联动盘提醒", True)))
        self.cb_link_on.stateChanged.connect(lambda _c: self._save_link_cfg())
        g1l.addWidget(self.cb_link_on)
        row = QHBoxLayout()
        row.addWidget(QLabel("某个软件在 C 盘超过"))
        self.sp_link_gb = QDoubleSpinBox()
        self.sp_link_gb.setRange(0.5, 100.0)
        self.sp_link_gb.setSingleStep(0.5)
        self.sp_link_gb.setDecimals(1)
        self.sp_link_gb.setSuffix(" GB")
        self.sp_link_gb.setValue(float(cfg.get("联动盘阈值GB", 2.0) or 2.0))
        self.sp_link_gb.valueChanged.connect(lambda _v: self._save_link_cfg())
        row.addWidget(self.sp_link_gb)
        row.addWidget(QLabel("就提醒一次"))
        row.addSpacing(18)
        row.addWidget(QLabel("默认放到"))
        self.cmb_link_target = QComboBox()
        self.cmb_link_target.addItem("每次问我", "")
        try:
            _drvs = guard_drives.list_drives()
        except Exception:
            _drvs = []
        sys_letter = (engine.detect_drives()[0][0] if engine.detect_drives() else "C")
        for d in _drvs:
            if d["letter"] == sys_letter:
                continue
            self.cmb_link_target.addItem(
                f"{d['letter']} 盘（剩 {engine.human_size(d['free'])}）",
                f"{d['letter']}:\\{guard_linkdisk.DEFAULT_TARGET_DIRNAME}")
        want = str(cfg.get("联动盘目标盘") or "")
        for i in range(self.cmb_link_target.count()):
            if self.cmb_link_target.itemData(i) == want:
                self.cmb_link_target.setCurrentIndex(i)
                break
        self.cmb_link_target.currentIndexChanged.connect(lambda _i: self._save_link_cfg())
        row.addWidget(self.cmb_link_target)
        row.addStretch(1)
        g1l.addLayout(row)
        lay.addWidget(g1)

        # ---- 表 + 操作 ----
        g2, g2l = self._card()
        g2l.addLayout(self._card_title("体检结果", "按占用从大到小排"))
        bar = QHBoxLayout()
        self.lbl_link = QLabel()
        self.lbl_link.setWordWrap(True)
        self.lbl_link.setStyleSheet(
            f"color:{GT.C['ink2']};font-size:{GT.human_font(12.5)}pt;")
        bar.addWidget(self.lbl_link, 1)
        b_scan = QPushButton("🔍 立即体检")
        b_scan.clicked.connect(self._link_scan)
        b_make = GT.style_button(QPushButton("🔗 创建联动盘"), "primary")
        b_make.clicked.connect(self._link_make)
        b_undo = QPushButton("↩️ 还原到 C 盘")
        b_undo.clicked.connect(self._link_undo)
        b_never = QPushButton("不再提示")
        b_never.clicked.connect(self._link_never)
        for b in (b_scan, b_make, b_undo, b_never):
            bar.addWidget(b)
        g2l.addLayout(bar)

        self.link_tree = QTreeWidget()
        self.link_tree.setColumnCount(4)
        self.link_tree.setHeaderLabels(["软件", "在 C 盘占", "状态", "数据位置"])
        self.link_tree.setRootIsDecorated(False)
        self.link_tree.setAlternatingRowColors(True)
        self.link_tree.setMinimumHeight(240)
        hh = self.link_tree.header()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.link_tree.itemDoubleClicked.connect(
            lambda *_: self._link_make())
        g2l.addWidget(self.link_tree)
        lay.addWidget(g2, 1)
        self._refresh_linkdisk()
        return w

    def _save_link_cfg(self):
        cfg = self.guard.config
        cfg["联动盘提醒"] = bool(self.cb_link_on.isChecked())
        cfg["联动盘阈值GB"] = float(self.sp_link_gb.value())
        cfg["联动盘目标盘"] = str(self.cmb_link_target.currentData() or "")
        try:
            self.guard.save_config()
        except Exception:
            pass

    def _refresh_linkdisk(self):
        if not hasattr(self, "link_tree"):
            return
        t = guard_linkdisk.tracker
        cur = self._cur_link_key()
        self.link_tree.clear()
        rows = sorted(t.apps.items(), key=lambda kv: -(kv[1].get("size") or 0))
        linked = freed = 0
        for key, rec in rows:
            size = int(rec.get("size") or 0)
            status = t.status(key)
            dirs = rec.get("dirs") or []
            pos = dirs[0] if dirs else "（还没定位到数据目录，可点「立即体检」）"
            if len(dirs) > 1:
                pos += f" 等 {len(dirs)} 处"
            node = QTreeWidgetItem([
                rec.get("name") or key,
                engine.human_size(size) if size else "—",
                status, pos])
            node.setData(0, Qt.UserRole, key)
            if dirs:
                node.setToolTip(3, "\n".join(dirs))
            if status == "已建":
                linked += 1
                freed += size
            self.link_tree.addTopLevelItem(node)
            if key == cur:
                self.link_tree.setCurrentItem(node)
        self.lbl_link.setText(
            f"共记录 {len(rows)} 个软件，已建联动盘 {linked} 个"
            + (f"，累计腾出约 {engine.human_size(freed)}" if freed else "")
            + "。提示会自动出现在托盘，不用一直开这个页面。")

    def _cur_link_key(self):
        it = self.link_tree.currentItem() if hasattr(self, "link_tree") else None
        return it.data(0, Qt.UserRole) if it else ""

    def _link_scan(self):
        if getattr(self, "_link_scanning", False):
            return
        self._link_scanning = True
        self.lbl_link.setText("正在体检：看看哪些软件在 C 盘存了东西…（几秒钟）")
        th = float(self.sp_link_gb.value())

        def work():
            n0 = len(guard_linkdisk.tracker.apps)
            try:
                guard_linkdisk.scan_running(threshold_gb=th, min_mb=80.0)
                guard_linkdisk.scan_installed(threshold_gb=th, min_mb=80.0)
            except Exception:
                pass
            n1 = len(guard_linkdisk.tracker.apps)
            self._link_scanning = False
            try:
                self.link_scan_done.emit({"added": n1 - n0, "total": n1})
            except Exception:
                pass

        threading.Thread(target=work, daemon=True).start()

    def _on_link_scan_done(self, res):
        self._refresh_linkdisk()
        added = int((res or {}).get("added", 0) or 0)
        self.lbl_link.setText(
            self.lbl_link.text() + f"（本次新发现 {added} 个软件）")

    def _link_make(self):
        key = self._cur_link_key()
        if not key:
            QMessageBox.information(self, APP_NAME, "先在列表里选一个软件。")
            return
        t = guard_linkdisk.tracker
        rec = t.get(key)
        if rec.get("linked"):
            QMessageBox.information(
                self, APP_NAME,
                f"「{rec.get('name')}」已经建过联动盘了。\n"
                "要换位置请先「还原到 C 盘」，再重新创建。")
            return
        dirs = [d for d in (rec.get("dirs") or [])]
        if not dirs:
            app = {"name": rec.get("name"),
                   "dir_name": rec.get("dir_name") or rec.get("name"),
                   "app_dir": rec.get("app_dir"), "exe": rec.get("exe"),
                   "key": key}
            dirs = guard_linkdisk.find_data_dirs(app)
            if not dirs:
                QMessageBox.information(
                    self, APP_NAME,
                    "没找到这个软件在 C 盘的数据目录。\n"
                    "它可能把数据存在别的盘，或者还没开始产生数据。")
                return
            m = guard_linkdisk.measure(dirs, max_seconds=3.0)
            t.set_dirs(key, dirs, m["size"])
            t.save()
        name = rec.get("name") or key
        size = int(rec.get("size") or 0)
        target = str(self.guard.config.get("联动盘目标盘") or "").strip()
        if not target:
            target = self.guard.pick_drive(
                "选择放数据的盘",
                f"把「{name}」的数据放到哪个盘？\nC 盘只留门牌号，软件照旧能用。")
        if not target:
            return
        target = guard_linkdisk.normalize_target(target)
        ok = QMessageBox.question(
            self, APP_NAME,
            f"把「{name}」在 C 盘的 {engine.human_size(size) if size else '这些'}数据搬到：\n"
            f"{target}\n\n"
            "C 盘原地址会留一个「门牌号」，软件照旧能用；\n"
            "搬完可以随时在这里点「还原到 C 盘」。\n\n现在开始吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes)
        if ok != QMessageBox.StandardButton.Yes:
            return
        self.guard.config["联动盘目标盘"] = target
        try:
            self.guard.save_config()
        except Exception:
            pass
        self.lbl_link.setText(f"正在搬「{name}」的数据，请稍等（别关窗口）…")

        def work():
            try:
                res = guard_linkdisk.link_app(key, target, log=lambda *_: None)
            except Exception as e:
                res = {"ok": False, "detail": f"{type(e).__name__}: {e}"}
            try:
                self.link_job_done.emit("make", res)
            except Exception:
                pass

        threading.Thread(target=work, daemon=True).start()

    def _link_undo(self):
        key = self._cur_link_key()
        if not key:
            QMessageBox.information(self, APP_NAME, "先在列表里选一个软件。")
            return
        rec = guard_linkdisk.tracker.get(key)
        if not rec.get("linked"):
            QMessageBox.information(self, APP_NAME, "这个软件没有联动盘。")
            return
        name = rec.get("name") or key
        ok = QMessageBox.question(
            self, APP_NAME,
            f"把「{name}」的数据原样搬回 C 盘？\n\n"
            "搬回后会占用 C 盘空间，但软件和数据完全不受影响。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if ok != QMessageBox.StandardButton.Yes:
            return
        self.lbl_link.setText(f"正在把「{name}」的数据搬回 C 盘…")

        def work():
            try:
                res = guard_linkdisk.unlink_app(key, log=lambda *_: None)
            except Exception as e:
                res = {"ok": False, "detail": f"{type(e).__name__}: {e}"}
            try:
                self.link_job_done.emit("undo", res)
            except Exception:
                pass

        threading.Thread(target=work, daemon=True).start()

    def _link_never(self):
        key = self._cur_link_key()
        if not key:
            QMessageBox.information(self, APP_NAME, "先在列表里选一个软件。")
            return
        t = guard_linkdisk.tracker
        t.decide(key, "never")
        t.save()
        self._refresh_linkdisk()

    def _on_link_job_done(self, kind, res):
        res = res or {}
        self._refresh_linkdisk()
        if res.get("ok"):
            QMessageBox.information(
                self, APP_NAME, res.get("detail", "已完成") + "。")
        else:
            QMessageBox.warning(
                self, APP_NAME,
                "没能完成：" + str(res.get("detail", "未知原因"))
                + "\n\n所有文件都已保持在/还原到 C 盘原位，软件不受影响。")

    # ========================================================
    # 设置
    # ========================================================
    def _build_settings_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(14)
        cfg = self.guard.config

        # ---- 页头 ----
        head = QHBoxLayout()
        hv = QVBoxLayout()
        hv.setSpacing(2)
        h1 = QLabel("设置")
        h1.setStyleSheet(f"font-size:{GT.human_font(20)}pt;font-weight:700;")
        sub = QLabel("盯多严、问多勤，都由你说了算")
        sub.setStyleSheet(f"color:{GT.C['ink3']};font-size:{GT.human_font(13)}pt;")
        hv.addWidget(h1)
        hv.addWidget(sub)
        head.addLayout(hv)
        head.addStretch(1)
        b_save_top = GT.style_button(QPushButton("保存设置"), "primary")
        b_save_top.clicked.connect(self._save_settings)
        head.addWidget(b_save_top)
        lay.addLayout(head)

        # ---- 守护开关 ----
        g1, gl = self._card()
        gl.addLayout(self._card_title("守护开关"))
        self.sw = {}
        for key, title, desc in (
                ("全盘拦截", "全部写入拦截", "监听整个 C 盘（系统目录自动排除），往哪存都问"),
                ("搬家后原位置留链接", "搬家后原位置留链接", "开启：搬走的目录在 C 盘原位置留透明链接，依赖原路径的软件不受影响；关闭：C 盘原位置不留任何东西"),
                ("删除保护", "删除保护", "回收站删除时提醒，并先送隔离区"),
                ("聚合提示", "聚合监控", "同一来源的零散写入合并成一次询问，不刷屏"),
                ("监控软件安装", "安装哨兵", "软件装进 C 盘时提醒"),
                ("空间告警", "C 盘剩余空间不足告警", "低于告警线时在托盘提醒")):
            row = GT.SwitchRow(title, desc, bool(cfg.get(key, True)))
            self.sw[key] = row.sw
            gl.addWidget(row)
        lay.addWidget(g1)

        # ---- v6.14：可选监控盘 ----
        g_drv, gdl = self._card()
        gdl.addLayout(self._card_title("监控盘选择", "不勾任何盘 = 只保护系统盘"))
        d1 = QLabel("勾选要拦截写入的盘。保存后 15 秒内生效，不用重启；"
                    "U 盘插入 / 拔出会自动跟着变。")
        d1.setStyleSheet(f"color:{GT.C['ink2']};font-size:{GT.human_font(12.5)}pt;")
        d1.setWordWrap(True)
        gdl.addWidget(d1)
        self.drive_checks = {}
        try:
            _drives = guard_drives.list_drives()
        except Exception:
            _drives = []
        _raw = {str(x).strip().upper()[:1]
                for x in (cfg.get("监控盘") or []) if str(x).strip()}
        if not _raw:
            _raw = {guard_policy.system_letter()}
        for d in _drives:
            cb = QCheckBox(f"{d['letter']} 盘 · {d['type_name']}"
                           f"（剩 {engine.human_size(d['free'])}）")
            cb.setChecked(d["letter"] in _raw)
            self.drive_checks[d["letter"]] = cb
            gdl.addWidget(cb)
        if not _drives:
            gdl.addWidget(QLabel("（没有检测到可用磁盘，将按系统盘保护）"))
        r_drv = QHBoxLayout()
        self.cb_watch_removable = QCheckBox("U 盘插入时自动纳入监控")
        self.cb_watch_removable.setChecked(bool(cfg.get("监控可移动盘")))
        self.cb_fast_relocate = QCheckBox("落盘后秒级迁移（命中限制规则时直接搬，不弹窗）")
        self.cb_fast_relocate.setChecked(bool(cfg.get("落盘后秒级迁移")))
        self.cb_fast_relocate.setToolTip(
            "保持「落盘后询问 / 迁移」路线，不做内核驱动：\n"
            "内核过滤需要 EV 签名 + WHQL 认证 + 64 位兼容 + 系统异常处理，\n"
            "稳定性代价太高。落盘稳定 1 秒后按你选过的盘自动搬走，更稳。")
        r_drv.addWidget(self.cb_watch_removable)
        r_drv.addWidget(self.cb_fast_relocate)
        r_drv.addStretch(1)
        gdl.addLayout(r_drv)
        lay.addWidget(g_drv)

        # ---- v6.14：拦截白名单 ----
        g_wl, gwl = self._card()
        gwl.addLayout(self._card_title("拦截白名单", "这些位置 / 进程一律不弹窗"))
        d2 = QLabel("每行一条：填目录（如 D:\\Games）或路径片段（如 SteamLibrary），"
                    "以 .exe 结尾的按进程名处理。命中的写入直接放行，不改文件、不删数据。")
        d2.setStyleSheet(f"color:{GT.C['ink2']};font-size:{GT.human_font(12.5)}pt;")
        d2.setWordWrap(True)
        gwl.addWidget(d2)
        self.wl_list = QListWidget()
        self.wl_list.setMaximumHeight(110)
        for v in (cfg.get("拦截白名单") or []):
            self.wl_list.addItem(QListWidgetItem("📁 " + str(v)))
        for v in (cfg.get("白名单进程") or []):
            self.wl_list.addItem(QListWidgetItem("⚙️ " + str(v) + "  [进程]"))
        gwl.addWidget(self.wl_list)
        r_wl = QHBoxLayout()
        self.le_wl = QLineEdit()
        self.le_wl.setPlaceholderText("目录路径，如 D:\\Games；或程序名，如 OneDrive.exe")
        b_wl_add = QPushButton("➕ 添加")
        b_wl_del = QPushButton("🗑 删除选中")
        b_wl_add.clicked.connect(self._wl_add)
        b_wl_del.clicked.connect(self._wl_del)
        r_wl.addWidget(self.le_wl, 1)
        r_wl.addWidget(b_wl_add)
        r_wl.addWidget(b_wl_del)
        gwl.addLayout(r_wl)
        lay.addWidget(g_wl)

        # ---- 阈值 ----
        g2, g2l = self._card()
        g2l.addLayout(self._card_title("阈值", "数值越小，询问越勤快"))
        gg = QGridLayout()
        gg.setSpacing(10)
        self.sp = {}
        for i, (key, label, maximum) in enumerate((
                ("单文件询问阈值MB", "非重点目录单文件询问下限（MB）", 10000),
                ("批量询问阈值MB", "批量合并询问阈值（MB）", 10000),
                ("聚合增长阈值MB", "聚合监控增长阈值（MB）", 100000),
                ("告警剩余GB", "剩余空间告警线（GB）", 500),
                ("告警空闲百分比", "剩余空间告警线（%，低于即提醒）", 100))):
            lab = QLabel(label)
            lab.setStyleSheet(f"color:{GT.C['ink2']};font-size:{GT.human_font(13)}pt;")
            sp = QSpinBox()
            sp.setRange(0, maximum)
            sp.setValue(int(cfg.get(key, 0)))
            sp.setFixedWidth(110)
            self.sp[key] = sp
            gg.addWidget(lab, i, 0)
            gg.addWidget(sp, i, 1, Qt.AlignmentFlag.AlignRight)
        g2l.addLayout(gg)
        lay.addWidget(g2)

        # ---- 启动与显示 ----
        g3, g3l = self._card()
        g3l.addLayout(self._card_title("启动与显示"))
        row_a = GT.SwitchRow("开机自动启动 C 盘守卫", "启动后缩在托盘，不打扰",
                             self._autostart_on())
        self.cb_autostart = row_a.sw
        g3l.addWidget(row_a)
        row_s = GT.SwitchRow("用内置对照表把路径翻译成软件名",
                             "仅本地文字关键词，无任何图标",
                             bool(cfg.get("内置来源识别", True)))
        self.cb_builtin_sig = row_s.sw
        self.cb_builtin_sig.setToolTip(
            "关掉后，「来源应用」这一列只显示文件夹名，不再出现任何软件名称。\n"
            "注意：无论这个开关如何，真正决定限制哪些软件的，都是你在下面\n"
            "「软件存储限制」里自己添加的规则。")
        g3l.addWidget(row_s)
        row_d = GT.SwitchRow("深度来源识别（数字签名 / 进程关联）",
                             "核验发布者与正在写入的进程，稍慢但更准",
                             bool(cfg.get("深度来源识别", False)))
        self.cb_deep_attr = row_d.sw
        self.cb_deep_attr.setToolTip(
            "开启后，每次扫描会对前 20 个来源目录读取 .exe 数字签名、\n"
            "列出证书发布者，并关联当前正在运行的进程；结果带缓存。\n"
            "单条详情随时可在「今日新增」里右键查看，与这个开关无关。")
        g3l.addWidget(row_d)
        lay.addWidget(g3)

        # ---- 软件存储限制 ----
        g_rule, gr = self._card(red=True)
        gr.addLayout(self._card_title("软件存储限制（我自己定的规则）", red=True))
        desc = QLabel(
            "把不想让它往 C 盘存东西的软件加进来（软件名你自己起，例如「酷狗音乐」）。\n"
            "以后这个软件一往 C 盘写东西，就会先问你、再由你选一个盘搬走。\n"
            "规则只存本地，不预置任何品牌名单。")
        desc.setStyleSheet(f"color:{GT.C['ink2']};font-size:{GT.human_font(13)}pt;")
        desc.setWordWrap(True)
        gr.addWidget(desc)
        self.lab_rules = QLabel()
        self.lab_rules.setWordWrap(True)
        self.lab_rules.setStyleSheet(
            f"background:{GT.C['amber_soft']};color:#9A6A14;border-radius:8px;"
            f"padding:3px 12px;font-size:{GT.human_font(12.5)}pt;")
        gr.addWidget(self.lab_rules, 0, Qt.AlignmentFlag.AlignLeft)
        self._refresh_rules_label()
        b_rules = GT.style_button(QPushButton("管理限制的软件…"), "blue")
        b_rules.setMinimumHeight(34)
        b_rules.clicked.connect(self._open_rules)
        gr.addWidget(b_rules, 0, Qt.AlignmentFlag.AlignLeft)
        lay.addWidget(g_rule)

        # ---- 关于与声明 ----
        g_about, ga = self._card()
        ga.addLayout(self._card_title("关于与声明"))
        lbl_about = QLabel(
            f"{APP_NAME} · 本地运行，不联网、不上传任何数据。\n"
            "软件图标与全部代码均为原创；界面中提及的第三方应用名称\n"
            "（如微信、QQ、Chrome 等）仅用于识别文件来源，商标归各自权利人所有。")
        lbl_about.setStyleSheet(f"color:{GT.C['ink3']};font-size:{GT.human_font(12.5)}pt;")
        lbl_about.setWordWrap(True)
        ga.addWidget(lbl_about)
        b_notice = GT.style_button(QPushButton("查看第三方组件声明"), "sm")
        b_notice.setMinimumWidth(
            b_notice.fontMetrics().horizontalAdvance(b_notice.text()) + 30)
        b_notice.clicked.connect(self._open_notices)
        ga.addWidget(b_notice, 0, Qt.AlignmentFlag.AlignLeft)
        lay.addWidget(g_about)

        lay.addStretch(1)
        return w

    def _refresh_rules_label(self):
        try:
            rs = guard_rules.rules
            act = [r for r in rs.rules if r.get("enabled", True)]
            if not rs.rules:
                self.lab_rules.setText("当前：还没有添加任何限制。")
                return
            names = "、".join(r.get("name", "") for r in act[:6])
            if len(act) > 6:
                names += f" 等 {len(act)} 个"
            off = len(rs.rules) - len(act)
            extra = f"（另有 {off} 条已停用）" if off else ""
            self.lab_rules.setText(f"当前已限制 {len(act)} 个：{names}{extra}")
        except Exception:
            self.lab_rules.setText("")

    def _open_rules(self):
        dlg = RulesDialog(self)
        dlg.exec()
        self._refresh_rules_label()
        try:
            guard_rules.rules.save()
        except Exception:
            pass

    def _open_notices(self):
        """打开第三方组件声明文件（没有则现场生成一份基础版）。"""
        notice = _resource("THIRD_PARTY_NOTICES.txt")
        if not notice.exists():
            try:
                notice.write_text(
                    "C盘守卫 第三方组件声明\n\n"
                    "1. Python 3（PSF License）\n"
                    "2. PySide6 / Qt 6（LGPLv3，动态链接，用户可替换 Qt 库）\n"
                    "3. PyInstaller（GPLv2 + bootloader 例外，仅开发期打包工具）\n"
                    "4. Pillow（MIT-CMU，仅开发期生成图标）\n\n"
                    "商标声明：界面中提及的第三方应用名称（Windows、微信、QQ、\n"
                    "Chrome、Steam、NVIDIA 等）仅用于识别文件来源，商标归各自\n"
                    "权利人所有，本软件与上述厂商无任何隶属或背书关系。\n\n"
                    "本软件图标与代码均为原创，未使用外部图片或图标素材。\n",
                    encoding="utf-8")
            except Exception:
                pass
        try:
            os.startfile(str(notice))          # noqa: S606 本机打开文本文件
        except Exception as e:
            QMessageBox.information(self, APP_NAME, f"声明文件位于：\n{notice}\n\n({e})")

    def _autostart_on(self) -> bool:
        """自启开关的初始状态：以配置为准（v6.16 起不再读注册表）。"""
        try:
            return bool(self.guard.config.get("开机自启", True))
        except Exception:
            return False

    def _set_autostart(self, on: bool):
        """写配置 + 交由引擎统一同步注册表（避免两处各写一个参数）。"""
        try:
            self.guard.config["开机自启"] = bool(on)
            self.guard.save_config()
            self.guard.ensure_autostart()
        except Exception:
            pass

    def _wl_add(self):
        v = self.le_wl.text().strip()
        if not v:
            return
        if v.lower().endswith((".exe", ".com")):
            self.wl_list.addItem(QListWidgetItem("⚙️ " + v + "  [进程]"))
        else:
            self.wl_list.addItem(QListWidgetItem("📁 " + v))
        self.le_wl.clear()

    def _wl_del(self):
        for it in self.wl_list.selectedItems():
            self.wl_list.takeItem(self.wl_list.row(it))

    def _save_settings(self):
        cfg = self.guard.config
        for key, cb in self.sw.items():
            cfg[key] = cb.isChecked()
        for key, sp in self.sp.items():
            cfg[key] = sp.value()
        # 内置来源对照表开关：立即生效
        try:
            on = self.cb_builtin_sig.isChecked()
            cfg["内置来源识别"] = on
            guard_today.set_builtin_signatures(on)
        except Exception:
            pass
        # v6.14：可选监控盘 + 白名单（保存后立即重算监听，不用重启）
        try:
            cfg["监控盘"] = [l for l, cb in self.drive_checks.items()
                             if cb.isChecked()]
            cfg["监控可移动盘"] = self.cb_watch_removable.isChecked()
            cfg["落盘后秒级迁移"] = self.cb_fast_relocate.isChecked()
            cfg["深度来源识别"] = self.cb_deep_attr.isChecked()
            paths, procs = [], []
            for i in range(self.wl_list.count()):
                t = self.wl_list.item(i).text()
                if t.startswith("⚙️ "):
                    v = t[2:].replace("  [进程]", "").strip()
                    if v:
                        procs.append(v)
                else:
                    v = t[2:].strip() if t.startswith("📁 ") else t.strip()
                    if v:
                        paths.append(v)
            cfg["拦截白名单"] = paths
            cfg["白名单进程"] = procs
            cfg["全盘监控根"] = guard_policy.roots(cfg)
            self.guard.refresh_watchers()
        except Exception:
            pass
        cfg["开机自启"] = self.cb_autostart.isChecked()
        self.guard.save_config()
        self._set_autostart(self.cb_autostart.isChecked())
        self._refresh_rules_label()
        QMessageBox.information(self, APP_NAME,
                                "设置已保存。阈值与监控盘 / 白名单即刻生效，\n"
                                "监听线程会在 15 秒内自动同步，不需要重启程序。")

    # ---------- 工具 ----------
    def _do_dashboard(self):
        def work():
            try:
                guard_dashboard.dashboard(open_html=True)
            except Exception:
                pass
        threading.Thread(target=work, daemon=True).start()

    def _do_weekly(self):
        def work():
            try:
                out = guard_dashboard.weekly_report()
                os.startfile(out)
            except Exception:
                pass
        threading.Thread(target=work, daemon=True).start()

    def _open_logdir(self):
        try:
            os.startfile(engine.LOG_DIR)
        except Exception:
            pass

    # ---------- 托盘 / 关闭行为 ----------
    def _tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.show_up()

    def show_up(self):
        self.showNormal()
        self.activateWindow()
        self.raise_()

    def closeEvent(self, ev):
        # × = 缩到托盘，不退出
        ev.ignore()
        self.hide()
        self.tray.show()
        if not self._tray_hinted:
            self._tray_hinted = True
            self.tray.showMessage(
                "C盘守卫仍在后台运行",
                "点这里打开主界面；右键托盘图标 →「退出守卫」才会停止保护。",
                QSystemTrayIcon.MessageIcon.Information, 5000)

    def real_quit(self):
        r = bridge.ask(APP_NAME,
                       "退出后 C 盘将不再受保护（新文件写入不会提醒、删除不会隔离）。\n\n确定退出吗？",
                       "yesno", "warning")
        if r != IDYES:
            return
        try:
            self.guard.stop_evt.set()
        except Exception:
            pass
        self.tray.hide()
        QApplication.quit()


# ============================================================
# 入口
# ============================================================

def main():
    global _guard_ref

    # 本机适配：数据目录若带着别的电脑的扫描数据（整个目录拷贝过来的情况），
    # 自动归档重建，保证看到的一定是这台电脑自己的内容。
    try:
        import guard_appdir
        _r = guard_appdir.ensure_local_data()
        if _r.get("purged"):
            print("[守卫] 已按本机重新初始化，旧数据归档到：", _r.get("backup"))
    except Exception as _e:
        print("[守卫] 本机适配检查失败（不影响使用）：", _e)

    # 高 DPI 下按实际缩放逐像素渲染，避免系统位图拉伸造成的文字发虚
    try:
        QApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    except Exception:
        pass

    minimized = ("--minimized" in sys.argv) or ("--silent" in sys.argv)

    # 单实例
    if engine.single_instance_lock() is None:
        app = QApplication.instance() or QApplication(sys.argv)
        QMessageBox.warning(None, APP_NAME,
                            "已经有 C盘守卫 在运行了（可能在托盘里）。\n"
                            "请先退出已运行的实例再启动。")
        return

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setWindowIcon(QIcon(str(ICON_PATH)) if ICON_PATH.exists() else
                      app.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon))
    # 统一主题（设计稿配色 + 字体）
    GT.apply(app)

    # 桥接：所有引擎弹窗走 Qt
    bridge_ui = BridgeUI()
    engine.alert_box = qt_alert_box
    bridge.attach(bridge_ui, main_thread_id=threading.get_ident())

    guard = GuiGuard()
    _guard_ref = guard
    # 内置来源对照表开关（用户可在设置里关掉）
    try:
        guard_today.set_builtin_signatures(
            bool(guard.config.get("内置来源识别", True)))
    except Exception:
        pass

    # 守护引擎放后台线程（与 GUI 同进程，弹窗经桥接回到主线程）
    t = threading.Thread(target=guard.run, daemon=True,
                         name="GuardEngine")
    t.start()

    win = MainWindow(guard, minimized=minimized)
    app.exec()


if __name__ == "__main__":
    main()
