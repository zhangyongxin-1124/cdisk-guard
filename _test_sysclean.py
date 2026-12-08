# -*- coding: utf-8 -*-
"""_test_sysclean.py — 系统缓存清理引擎 guard_sysclean 专项测试（v6.20）。

全部用 mock 替身，不碰真实 C 盘、不调 tasklist、不真删文件。
覆盖：scan 三层分类（user/system/guide）· busy 占用检测 · dry_run 只列不删 ·
      真实清理走 clean_dir · 系统级永不被 clean 处理 · 异常兜底。
"""
import os
import sys
import tempfile
import shutil
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import guard_sysclean as sc
import guard_paths as gp
import guard_wizard as gw

PASS = FAIL = 0


def chk(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


# ---- 替身数据 ----
FAKE_APP = [
    ({"key": "edge_cache", "label": "Edge 浏览器缓存", "category": "缓存",
      "action": "clean", "note": "清掉不影响收藏"},
     Path(r"C:\Users\u\AppData\Local\Microsoft\Edge\Cache"), 500 * 1024 * 1024, 120),
    ({"key": "thumbnail", "label": "缩略图缓存", "category": "缓存",
      "action": "clean", "note": "清掉后重建"},
     Path(r"C:\Users\u\AppData\Local\Microsoft\Windows\Explorer"), 300 * 1024 * 1024, 50),
    ({"key": "wechat_files", "label": "微信 聊天文件", "category": "应用数据",
      "action": "migrate", "note": ""},
     Path(r"C:\Users\u\Documents\WeChat Files"), 2 * 1024 ** 3, 3000),
    ({"key": "wechat_cache", "label": "微信 运行缓存", "category": "缓存",
      "action": "both", "note": ""},
     Path(r"C:\Users\u\AppData\Roaming\Tencent\WeChat"), 800 * 1024 * 1024, 200),
]

FAKE_SYSTEM = [
    ({"key": "win_update", "label": "Windows 更新下载缓存", "category": "系统",
      "action": "clean", "note": "磁盘清理也能清"},
     Path(r"C:\Windows\SoftwareDistribution\Download"), 2 * 1024 ** 3, 100),
    ({"key": "windows_old", "label": "Windows.old（旧系统残留）", "category": "系统",
      "action": "clean", "note": "确认新系统没问题后可删"},
     Path(r"C:\Windows.old"), 10 * 1024 ** 3, 500),
]


def main():
    # ---- 1. scan 三层分类 ----
    gp.scan_app_targets = lambda home, min_mb=20.0, progress=None: FAKE_APP
    gp.scan_system_targets = lambda sysroot, min_mb=200.0: FAKE_SYSTEM
    gw.running_procs = lambda keys: set()
    r = sc.scan(min_mb=20.0)
    chk("S1 user 只含 action=clean 的纯缓存（2 项，排除 migrate/both）",
        len(r["user"]) == 2 and all(u["key"] in ("edge_cache", "thumbnail")
                                     for u in r["user"]))
    chk("S2 user 按体积降序（edge 500MB 在 thumbnail 300MB 前）",
        r["user"][0]["key"] == "edge_cache")
    chk("S3 system 只列清单（2 项）",
        len(r["system"]) == 2 and all(s["key"] in ("win_update", "windows_old")
                                      for s in r["system"]))
    chk("S4 guide 含传递优化 + 还原点",
        len(r["guide"]) == 2 and {g["key"] for g in r["guide"]}
        == {"delivery_opt", "restore_point"})
    chk("S5 total = 用户级可释放总量（500+300 MB）",
        r["total"] == (500 + 300) * 1024 * 1024)

    # ---- 2. busy 占用检测 ----
    gw.running_procs = lambda keys: {"msedge"}   # Edge 正在运行
    r2 = sc.scan(min_mb=20.0)
    edge = next(u for u in r2["user"] if u["key"] == "edge_cache")
    thumb = next(u for u in r2["user"] if u["key"] == "thumbnail")
    chk("S6 运行中的软件被标记 busy（Edge）", edge["busy"] == ["msedge"])
    chk("S7 未运行的软件 busy 为空（缩略图）", thumb["busy"] == [])

    # ---- 3. dry_run 只列不删 ----
    gw.running_procs = lambda keys: set()
    items = sc.scan(min_mb=20.0)["user"]
    res = sc.clean(items, dry_run=True)
    chk("S8 dry_run 只预览：freed=总量、removed=0、dry_run=True",
        res["dry_run"] is True and res["freed"] == (500 + 300) * 1024 * 1024
        and res["removed"] == 0 and len(res["fail"]) == 0)

    # ---- 4. 真实清理走 clean_dir ----
    calls = []
    gw.clean_dir = lambda path, log=print: (calls.append(str(path))
                                            or {"ok": True, "stage": "完成",
                                                "detail": "ok", "size": 100 * 1024 * 1024,
                                                "files": 5})
    r3 = sc.scan(min_mb=20.0)
    res2 = sc.clean(r3["user"], dry_run=False)
    chk("S9 真实清理：对每个用户级项调用 clean_dir（2 次）", len(calls) == 2)
    chk("S10 真实清理汇总：removed=10、freed=2×100MB",
        res2["removed"] == 10 and res2["freed"] == 200 * 1024 * 1024
        and len(res2["fail"]) == 0)

    # ---- 5. 系统级被引擎兜底拦截（铁律「系统目录永不碰」在引擎层落实）----
    calls2 = []
    gw.clean_dir = lambda path, log=print: (calls2.append(str(path))
                                            or {"ok": True, "stage": "完成",
                                                "detail": "ok", "size": 0, "files": 0})
    r4 = sc.scan(min_mb=20.0)
    # 故意把 system 项（Windows 目录）塞进 clean，验证引擎拒绝、不调用 clean_dir
    res_sys = sc.clean(r4["system"], dry_run=False)
    chk("S11 系统目录（Windows 更新缓存/Windows.old）被引擎拦截，不调用 clean_dir",
        len(calls2) == 0 and len(res_sys["fail"]) == 2
        and all(f["stage"] == "禁止清理" for f in res_sys["fail"]))
    # 传递优化（GUIDE_EXTRAS 里的系统级路径）也应被拦截
    res_guide = sc.clean([{"key": "delivery_opt", "name": "传递优化",
                           "path": r"C:\Windows\SoftwareDistribution\DeliveryOptimization",
                           "size": 1, "files": 1, "note": "", "busy": []}],
                         dry_run=False)
    chk("S12 传递优化（系统级）被引擎拦截，不调用 clean_dir",
        len(calls2) == 0 and len(res_guide["fail"]) == 1
        and res_guide["fail"][0]["stage"] == "禁止清理")

    # ---- 6. busy 项跳过 + 异常兜底 ----
    calls3 = []
    gw.clean_dir = lambda path, log=print: (calls3.append(str(path))
                                            or {"ok": True, "stage": "完成",
                                                "detail": "ok", "size": 0, "files": 0})
    busy_item = {"key": "x", "name": "X", "path": r"C:\Users\u\AppData\Local\X",
                 "size": 1, "files": 1, "note": "", "busy": ["xapp"]}
    sc.clean([busy_item], dry_run=False)
    chk("S13 busy 项被跳过，不调用 clean_dir", len(calls3) == 0)

    gw.clean_dir = lambda path, log=print: (_ for _ in ()).throw(OSError("占用"))
    res3 = sc.clean([{"key": "x", "name": "X",
                      "path": r"C:\Users\u\AppData\Local\Y",
                      "size": 1, "files": 1, "note": "", "busy": []}], dry_run=False)
    chk("S14 清理异常被捕获进 fail，不中断", len(res3["fail"]) == 1
        and res3["fail"][0]["stage"] == "清理失败")

    print(f"\n结果：PASS {PASS} / FAIL {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
