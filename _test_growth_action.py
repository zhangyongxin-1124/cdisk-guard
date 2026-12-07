# -*- coding: utf-8 -*-
"""v6.19 聚合搬家 action 分流回归测试。

背景：v6.18 之前聚合搬家链路把 target 的 action 字段丢了，导致
「临时文件（%TEMP%）」这类 action=clean 的分类被当成 migrate 搬家，
目标目录一旦已存在就「跳过 / 目标已存在」失败、永远搬不动。

本测试锁定三处：
  1. sync_targets 把 action 存进 state（migrate/clean/both 三档）
  2. 老版本 state（无 action）在 sync_targets 时被补上正确 action
  3. check 返回的 alert 带 action 字段
  4. handle_growth 按 action 分流：clean→clean_dir（清理，不选盘）、
     migrate/both→migrate_app_dir（搬家，选盘）

运行：python _test_growth_action.py     （全绿退出码 0）
"""
import os
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

PASS, FAIL = [], []


def ck(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS  " if cond else "FAIL  ") + name
          + ("" if cond else f"  → {detail}"))


import guard_growth
import guard_paths as gp

# 用临时文件替换 STATE_FILE，避免污染真实运行状态
_tmpdir = tempfile.mkdtemp(prefix="growth_action_")
guard_growth.STATE_FILE = Path(_tmpdir) / "growth_state.json"

# mock scan_app_targets：返回三种 action 的固定 targets
# 用真实存在的目录，避免 sync_targets 末尾「不存在即移除」的清理逻辑误删
for _sub in ("a", "b", "c"):
    (Path(_tmpdir) / _sub).mkdir(parents=True, exist_ok=True)
FAKE = [
    ({"key": "wechat_files", "label": "微信 聊天文件", "rels": [],
      "category": "应用数据", "action": "migrate"}, Path(_tmpdir) / "a", 100, 5),
    ({"key": "temp_user", "label": "临时文件（%TEMP%）", "rels": [],
      "category": "缓存", "action": "clean"}, Path(_tmpdir) / "b", 200, 8),
    ({"key": "wechat_cache", "label": "微信 运行缓存", "rels": [],
      "category": "缓存", "action": "both"}, Path(_tmpdir) / "c", 300, 9),
]
gp.scan_app_targets = lambda home, min_mb=20.0, progress=None: FAKE


# ---- 1. sync_targets 存 action ----
m = guard_growth.GrowthMonitor({})
m.state["apps"] = {}
m.sync_targets()
saved = m.state["apps"]
ck("sync_targets 存入 action=migrate", saved["wechat_files"].get("action") == "migrate")
ck("sync_targets 存入 action=clean", saved["temp_user"].get("action") == "clean")
ck("sync_targets 存入 action=both", saved["wechat_cache"].get("action") == "both")


# ---- 2. 老版本 state（无 action）被补上正确 action ----
m2 = guard_growth.GrowthMonitor({})
m2.state["apps"] = {"temp_user": {"label": "临时文件",
                                  "path": str(Path(_tmpdir) / "b"),
                                  "baseline": 0, "baseline_ts": 0,
                                  "last_ask": 0, "muted": False}}
m2.sync_targets()
ck("老数据补上 action=clean", m2.state["apps"]["temp_user"].get("action") == "clean",
   str(m2.state["apps"]["temp_user"]))


# ---- 3. check 返回 alert 带 action ----
_alert_dir = tempfile.mkdtemp(prefix="growth_alert_")
m3 = guard_growth.GrowthMonitor({})
m3.state["apps"] = {
    "temp_user": {"label": "临时文件", "path": _alert_dir, "action": "clean",
                  "baseline": 0, "baseline_ts": 0, "last_ask": 0, "muted": False},
    "wechat_files": {"label": "微信文件", "path": _alert_dir, "action": "migrate",
                     "baseline": 0, "baseline_ts": 0, "last_ask": 0, "muted": False},
}
_orig_dir_size = gp.dir_size
gp.dir_size = lambda p: (600 * 2 ** 20, 10, False)   # 600MB，触发 500MB 阈值
try:
    m3.last_check = 0
    alerts = m3.check(force=True)
finally:
    gp.dir_size = _orig_dir_size
by_key = {a["key"]: a for a in alerts}
ck("check alert 带 action=clean", by_key.get("temp_user", {}).get("action") == "clean")
ck("check alert 带 action=migrate",
   by_key.get("wechat_files", {}).get("action") == "migrate")


# ---- 4. handle_growth 按 action 分流 ----
import c_disk_guard as cg
import guard_wizard as gw

_orig = {
    "alert_box": cg.alert_box, "disk_state": cg.disk_state,
    "clean_dir": gw.clean_dir, "migrate_app_dir": gw.migrate_app_dir,
    "load_migrations": gw.load_migrations, "save_migrations": gw.save_migrations,
}

g = cg.Guard.__new__(cg.Guard)
g.self_actions = {}
g.growth = guard_growth.GrowthMonitor({})
g.pick_drive = lambda title, prompt: "F:\\"
g.log = lambda *a, **k: None
g.growth.settle = lambda key: None

cg.alert_box = lambda *a, **k: cg.IDYES
cg.disk_state = lambda: {"used": 1, "total": 2, "pct": 50.0, "free": 1,
                         "icon": "i", "level": "l"}

records = []


def _fake_clean(p, log=None):
    records.append("clean")
    return {"ok": True, "stage": "完成", "detail": "清理了"}


def _fake_migrate(p, dst, log=None, keep_link=True):
    records.append("migrate")
    return {"ok": True, "stage": "完成", "detail": "搬了"}


gw.clean_dir = _fake_clean
gw.migrate_app_dir = _fake_migrate
gw.load_migrations = lambda: []
gw.save_migrations = lambda rows: None

try:
    records.clear()
    g.handle_growth({"kind": "app", "key": "temp_user", "label": "临时文件",
                     "path": Path("C:/temp"), "cur": 100, "delta": 50,
                     "action": "clean"})
    ck("clean 分类走清理（不搬家）", records == ["clean"], str(records))

    records.clear()
    g.handle_growth({"kind": "app", "key": "wechat_files", "label": "微信文件",
                     "path": Path("C:/wechat"), "cur": 100, "delta": 50,
                     "action": "migrate"})
    ck("migrate 分类走搬家", records == ["migrate"], str(records))

    records.clear()
    g.handle_growth({"kind": "app", "key": "wechat_cache", "label": "微信缓存",
                     "path": Path("C:/cache"), "cur": 100, "delta": 50,
                     "action": "both"})
    ck("both 分类走搬家（可逆安全默认）", records == ["migrate"], str(records))
finally:
    cg.alert_box = _orig["alert_box"]
    cg.disk_state = _orig["disk_state"]
    gw.clean_dir = _orig["clean_dir"]
    gw.migrate_app_dir = _orig["migrate_app_dir"]
    gw.load_migrations = _orig["load_migrations"]
    gw.save_migrations = _orig["save_migrations"]


# ---- 汇总 ----
print("=" * 70)
print("聚合搬家 action 分流测试  |  PASS %d/%d" % (len(PASS), len(PASS) + len(FAIL)))
for f in FAIL:
    print("  FAIL:", f)
sys.exit(0 if not FAIL else 1)
