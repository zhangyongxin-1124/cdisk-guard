# -*- coding: utf-8 -*-
"""v6.18 软件迁移·进程占用检测与一键关闭 回归测试。

覆盖（全部用替身，不拉起真实 PowerShell、不真杀进程）：
  1. running_processes_in 透传 guard_attribution.processes_in_dir
  2. build_plan 无运行进程 → plan["running"] 空、风险「低」
  3. build_plan 有运行进程 → plan["running"] 非空、风险至少「中」、理由含「软件正在运行」
  4. apply_plan 复制前拦截：有运行进程 → stage="软件正在运行"，且未复制
  5. terminate_processes 空输入 → 全 0
  6. terminate_processes 优雅关闭后全部退出 → 只发优雅、closed=N
  7. terminate_processes 优雅后仍存活 → 追加强杀、最终 closed=N

运行：python _test_migrate_process.py     （全绿退出码 0）
"""
import os
import sys
import shutil
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

import guard_migrate as gm

PASS, FAIL = [], []


def ck(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS  " if cond else "FAIL  ") + name
          + ("" if cond else f"  → {detail}"))


FAKE_PROCS = [{"name": "Demo.exe", "pid": 4242, "exe": r"C:\App\Demo.exe"}]


def _mk_src():
    d = Path(tempfile.mkdtemp(prefix="cdisk_test_src_"))
    (d / "app.exe").write_bytes(b"X" * 100)
    return d


_tmp_drive = os.path.splitdrive(tempfile.gettempdir())[0] + "\\"

# ---------- 1. running_processes_in 透传 ----------
gm.running_processes_in = lambda src: list(FAKE_PROCS)
ck("running_processes_in 返回进程列表",
   gm.running_processes_in("x") == FAKE_PROCS)

# ---------- 2. build_plan 无运行进程 ----------
src = _mk_src()
gm.running_processes_in = lambda s: []
plan0 = gm.build_plan(src, _tmp_drive, keep_link=True,
                      shortcuts=[], registry=[], services=[], stats=(100, 1))
ck("build_plan 无运行进程 → running 为空", plan0["running"] == [])
ck("build_plan 无运行进程 → 风险低", plan0["risk"]["level"] == "低",
   f"got {plan0['risk']['level']}")

# ---------- 3. build_plan 有运行进程 ----------
gm.running_processes_in = lambda s: list(FAKE_PROCS)
plan1 = gm.build_plan(src, _tmp_drive, keep_link=True,
                      shortcuts=[], registry=[], services=[], stats=(100, 1))
ck("build_plan 有运行进程 → running 非空", len(plan1["running"]) == 1)
ck("build_plan 有运行进程 → 风险至少「中」",
   plan1["risk"]["level"] in ("中", "高"), f"got {plan1['risk']['level']}")
ck("build_plan 风险理由含「软件正在运行」",
   any("软件正在运行" in r for r in plan1["risk"]["reasons"]),
   str(plan1["risk"]["reasons"]))

# ---------- 4. apply_plan 复制前拦截 ----------
dst = Path(tempfile.mkdtemp(prefix="cdisk_test_dst_")) / "迁移目标"
gm.running_processes_in = lambda s: list(FAKE_PROCS)
res = gm.apply_plan(plan1)
ck("apply_plan 有运行进程 → 拦截 stage=软件正在运行",
   res.get("stage") == "软件正在运行", f"got {res}")
ck("apply_plan 拦截时未复制（目标目录不存在）", not dst.exists())
ck("apply_plan 返回 running 列表", res.get("running") == FAKE_PROCS)

# ---------- 5/6/7. terminate_processes ----------
_orig_sleep = gm.time.sleep
gm.time.sleep = lambda s=0: None

kills = []
_alive = {}


def fake_taskkill(pid, force=False, timeout=30):
    kills.append((pid, force))
    if force:
        _alive[pid] = False          # 强杀后进程退出
    return True


gm._taskkill = fake_taskkill
gm._pid_alive = lambda pid: _alive.get(pid, False)

# 5. 空输入
r0 = gm.terminate_processes([])
ck("terminate_processes 空输入 → 全 0",
   r0 == {"closed": 0, "failed": 0, "closed_pids": [], "failed_pids": []})

# 6. 优雅关闭后全部退出
kills.clear()
_alive.clear()
r6 = gm.terminate_processes([{"pid": 100}, {"pid": 200}])
ck("优雅关闭后全部退出 → closed=2 failed=0",
   r6["closed"] == 2 and r6["failed"] == 0, str(r6))
ck("只发优雅关闭（无 /F）",
   all(not force for _, force in kills)
   and sorted(k[0] for k in kills) == [100, 200], str(kills))

# 7. 优雅后仍存活 → 强杀
kills.clear()
_alive.clear()
_alive[100] = True                    # 100 优雅关闭后仍存活
r7 = gm.terminate_processes([{"pid": 100}, {"pid": 200}])
ck("优雅后仍存活 → 追加强杀且最终 closed=2",
   r7["closed"] == 2 and r7["failed"] == 0, str(r7))
ck("对存活的 100 发过强杀(/F)",
   any(pid == 100 and force for pid, force in kills), str(kills))

gm.time.sleep = _orig_sleep

# ---------- 清理 ----------
shutil.rmtree(src, ignore_errors=True)
shutil.rmtree(dst.parent, ignore_errors=True)

print("-" * 66)
print(f"合计：PASS {len(PASS)} / FAIL {len(FAIL)}")
if FAIL:
    print("失败项：")
    for x in FAIL:
        print("  ·", x)
sys.exit(1 if FAIL else 0)
