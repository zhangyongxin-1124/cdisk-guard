# -*- coding: utf-8 -*-
"""组装发布包 CDiskGuard_V{版本}.zip（发版流程固定一环）。

用法：
    python _build_release.py            # 组装到上级目录（与 CDiskGuard_V*.zip 同层）
    python _build_release.py --out D:/  # 指定输出目录

流程：
    1. 从 README.md 提取「发布版 vX.Y.Z」作为版本号；
    2. 校验 dist/C盘守卫.exe 已打包存在；
    3. 组装 zip：exe + 使用说明（改名 使用说明.txt）+ README + LICENSE
       + THIRD_PARTY_NOTICES + guard_icon.ico + LICENSES/ 三份许可全文；
    4. 打印 zip 路径、大小与 SHA256（供 Release 正文引用）。
绝不打包任何 *.json 运行数据（_check_docs.py --zip 会兜底再验一遍）。
"""
import argparse
import hashlib
import os
import re
import sys
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUT = os.path.dirname(ROOT)  # 源码上级目录（F:\...\C盘守卫）


def read(p):
    with open(p, "r", encoding="utf-8") as f:
        return f.read()


def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=DEFAULT_OUT, help="输出目录（默认源码上级目录）")
    args = ap.parse_args()

    # 1. 版本号（以 README 为准）
    readme = read(os.path.join(ROOT, "README.md"))
    m = re.search(r"发布版\s*v([0-9]+\.[0-9]+\.[0-9]+)", readme)
    if not m:
        print("❌ 无法从 README.md 提取「发布版 vX.Y.Z」，请先确认版本号")
        return 1
    ver = m.group(1)

    # 2. exe 必须已打包
    exe = os.path.join(ROOT, "dist", "C盘守卫.exe")
    if not os.path.isfile(exe):
        print("❌ 未找到 dist/C盘守卫.exe，请先执行：")
        print("   pyinstaller --noconfirm --clean CDiskGuardGUI.spec")
        return 1

    out = os.path.join(args.out, "CDiskGuard_V%s.zip" % ver)
    os.makedirs(args.out, exist_ok=True)

    # 3. 组装清单（文件名 → 包内路径）
    items = [
        (exe, "C盘守卫.exe"),
        (os.path.join(ROOT, "使用说明_桌面版.txt"), "使用说明.txt"),
        (os.path.join(ROOT, "README.md"), "README.md"),
        (os.path.join(ROOT, "LICENSE"), "LICENSE"),
        (os.path.join(ROOT, "THIRD_PARTY_NOTICES.txt"), "THIRD_PARTY_NOTICES.txt"),
        (os.path.join(ROOT, "guard_icon.ico"), "guard_icon.ico"),
        (os.path.join(ROOT, "LICENSES", "LGPL-3.0.txt"), "LICENSES/LGPL-3.0.txt"),
        (os.path.join(ROOT, "LICENSES", "GPL-3.0.txt"), "LICENSES/GPL-3.0.txt"),
        (os.path.join(ROOT, "LICENSES", "Python-3.13-LICENSE.txt"),
         "LICENSES/Python-3.13-LICENSE.txt"),
    ]
    for src, _ in items:
        if not os.path.isfile(src):
            print("❌ 缺少文件：%s" % src)
            return 1

    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for src, arc in items:
            z.write(src, arc)

    size = os.path.getsize(out)
    print("✅ 已组装发布包：%s" % out)
    print("   版本 v%s ｜ 大小 %.2f MB ｜ %d 个文件" %
          (ver, size / 1048576, len(items)))
    print("   SHA256 %s" % sha256(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
