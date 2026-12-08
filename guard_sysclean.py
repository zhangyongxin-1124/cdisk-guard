# -*- coding: utf-8 -*-
"""
guard_sysclean.py — 系统缓存清理（v6.20 新增）
=============================================
定位呼应「别人清存量，我拦新增」：拦截住新增之后，那些「本来就该删的纯缓存」
也要有人来清 —— 这正是「轻清理」这块被方案点名的缺口。

两层设计（沿用既有铁律，不另起炉灶）：
  1. 用户级纯缓存（浏览器缓存 / 缩略图 / 开发工具缓存 / 崩溃转储 / 临时文件 …）
     → 可勾选清理，永久删除（删了会自动重建 / 重新下载）；
       dry_run 先列清单、默认不勾、正在被软件占用的一律跳过。
  2. 系统级缓存（Windows 更新缓存 / 传递优化 / Windows.old / Windows Temp）
     → 只列清单 + 引导到 Windows 自带工具（磁盘清理 / 存储感知 / 卸载入口），
       绝不自动删 —— 系统目录永不碰。

数据来源复用 guard_paths 的知识库（不重复造轮子）：
  - 用户级 = guard_paths.scan_app_targets() 里 action == "clean" 的项
  - 系统级 = guard_paths.scan_system_targets() + 本文件补充的「传递优化 / 还原点」
"""

import os
from pathlib import Path

import guard_paths as gp
import guard_wizard as gw

MB = 1024 * 1024


# ============================================================
# 系统级「只列不删」补充引导项（guard_paths.SYSTEM_TARGETS 之外）
# ============================================================
GUIDE_EXTRAS = [
    {
        "key": "delivery_opt",
        "label": "Windows 传递优化文件",
        "path": os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                            "SoftwareDistribution", "DeliveryOptimization"),
        "note": "系统更新在设备间分发更新包的缓存，可用磁盘清理或存储感知处理",
    },
    {
        "key": "restore_point",
        "label": "系统还原点占用",
        "path": "",   # 无固定路径，只做提示，不扫描、不删除
        "note": "还原点会占用几 GB～十几 GB；在「系统属性 → 系统保护」里可调整上限或删除旧点",
    },
]


def _home() -> Path:
    return Path(os.environ.get("USERPROFILE", ""))


def _sysroot() -> Path:
    """系统盘根（SYSTEM_TARGETS 的 rels 相对盘根，如 Windows/Temp、Windows.old）。"""
    return Path(os.environ.get("SystemRoot", r"C:\Windows")).parent


def _dir_size(p: str) -> int:
    """目录体积（0 表示不存在 / 不可读），复用 guard_paths 的统计（跳过 junction）。"""
    try:
        if not p or not os.path.isdir(p):
            return 0
        size, _cnt, _exe = gp.dir_size(p)
        return size
    except Exception:
        return 0


def _is_system_guarded(path: str) -> bool:
    """系统目录兜底拦截（铁律「系统目录永不碰」在引擎层的落实）。

    无论调用方传进来什么，以下路径一律拒绝清理：
      · Windows 系统目录本身（SystemRoot 及其子目录）
      · guard_paths.SYSTEM_TARGETS 覆盖的路径（Windows/Temp、更新缓存、Windows.old）
      · GUIDE_EXTRAS 里的系统级路径（传递优化）
    """
    pl = str(path).lower().rstrip("\\/")
    if not pl:
        return False
    win = os.environ.get("SystemRoot", r"C:\Windows").lower().rstrip("\\/")
    if pl == win or pl.startswith(win + "\\"):
        return True
    root = Path(os.environ.get("SystemRoot", r"C:\Windows")).parent
    for t in gp.SYSTEM_TARGETS:
        p = str(root / t["rels"][0]).lower().rstrip("\\/")
        if pl == p or pl.startswith(p + "\\"):
            return True
    for g in GUIDE_EXTRAS:
        p = str(g.get("path", "")).lower().rstrip("\\/")
        if p and (pl == p or pl.startswith(p + "\\")):
            return True
    return False


# ============================================================
# 扫描
# ============================================================

def scan(min_mb: float = 20.0) -> dict:
    """扫描可清理缓存（只读，不改动任何东西）。

    返回 dict：
      user   —— 用户级纯缓存 [{key,name,path,size,files,note,busy}]（可勾选清理）
      system —— 系统级只列清单 [{key,name,path,size,note}]（只引导不删）
      guide  —— 补充引导项 [{key,name,path,size,note}]（传递优化 / 还原点）
      total  —— 用户级可释放总量（字节）
    """
    home = _home()
    user = []

    # ---- 用户级：action == "clean" 的纯缓存 ----
    app_rows = gp.scan_app_targets(home, min_mb=min_mb)
    clean_keys = [t["key"] for t, _p, _s, _c in app_rows if t["action"] == "clean"]
    busy = gw.running_procs(clean_keys) if clean_keys else set()
    for t, p, size, cnt in app_rows:
        if t["action"] != "clean":
            continue
        blocked = [pr for pr in gw.KEY_PROCS.get(t["key"], []) if pr.lower() in busy]
        user.append({
            "key": t["key"], "name": t["label"], "path": str(p),
            "size": size, "files": cnt, "note": t.get("note", ""),
            "busy": blocked,
        })
    user.sort(key=lambda x: -x["size"])

    # ---- 系统级：只列清单，不自动删 ----
    system = []
    for t, p, size, _cnt in gp.scan_system_targets(_sysroot(), min_mb=200):
        system.append({
            "key": t["key"], "name": t["label"], "path": str(p),
            "size": size, "note": t.get("note", ""),
        })
    system.sort(key=lambda x: -x["size"])

    # ---- 补充引导项 ----
    guide = []
    for g in GUIDE_EXTRAS:
        p = g.get("path", "")
        guide.append({
            "key": g["key"], "name": g["label"], "path": p,
            "size": _dir_size(p), "note": g["note"],
        })
    guide.sort(key=lambda x: -x["size"])

    return {
        "user": user,
        "system": system,
        "guide": guide,
        "total": sum(u["size"] for u in user),
    }


# ============================================================
# 清理（只清理用户级纯缓存；系统级永不在本函数处理）
# ============================================================

def clean(items, dry_run=False, log=print) -> dict:
    """清理用户级纯缓存。

    items：scan()["user"] 里被用户勾选的项（dict，含 path/busy）。
    dry_run=True：只列清单与预计释放量，一个字节都不删。

    返回 dict：ok（明细）/ fail（明细）/ freed / removed / skipped / dry_run
    """
    freed = removed = skipped = 0
    ok, fail = [], []
    for it in items:
        name = it.get("name", "")
        path = it.get("path", "")
        if it.get("busy"):
            skipped += 1
            ok.append({"name": name, "path": path, "stage": "跳过",
                       "detail": f"{','.join(it['busy'])} 正在运行，请先退出"})
            continue
        if _is_system_guarded(path):
            fail.append({"name": name, "path": path, "stage": "禁止清理",
                         "detail": "系统级缓存，本工具不自动删除，请用 Windows 磁盘清理处理"})
            continue
        if dry_run:
            freed += it.get("size", 0)
            ok.append({"name": name, "path": path, "stage": "将清理",
                       "detail": f"预计释放 {gw.human_size(it.get('size', 0))}"})
            continue
        try:
            res = gw.clean_dir(Path(path), log=log)
        except Exception as e:
            res = {"ok": False, "stage": "清理失败",
                   "detail": f"{type(e).__name__}: {e}"}
        entry = {"name": name, "path": path, **res}
        if res.get("ok"):
            freed += res.get("size", 0)
            removed += res.get("files", 0)
            ok.append(entry)
        else:
            fail.append(entry)
    return {
        "ok": ok, "fail": fail, "freed": freed,
        "removed": removed, "skipped": skipped,
        "dry_run": bool(dry_run),
    }
