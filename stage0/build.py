#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stage0/build.py —— 编译 bf_run.exe 的唯一入口。

bf_run 依赖 stage0/lz4/ 里的 LZ4 解压代码，所以「编译 bf_run」不再是
单文件一条命令。把命令行集中在这里，测试与 compiler.py 都从这里取，
就不会出现「某处忘了加 lz4.c 导致链接失败」这种事了。

用法：
    python stage0/build.py                 # 编到 build/bf_run.exe
    python stage0/build.py -o path/to.exe  # 指到别处
"""

from __future__ import annotations

import subprocess
import sys
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SRC = HERE / "bf_run.c"
LZ4_C = HERE / "lz4" / "lz4.c"
DEFAULT_OUT = ROOT / "build" / "bf_run.exe"


def sources() -> list[Path]:
    """bf_run 需要的所有 .c 文件。"""
    return [SRC, LZ4_C]


def compile_argv(out: Path, opt: str = "-O2") -> list[str]:
    """返回编译 bf_run 的完整 argv（供测试/工具复用）。"""
    cc = os.environ.get("BFVMN_CC", "gcc")
    if Path(cc).name.lower() in ("cl", "cl.exe"):
        level = "/Od" if opt == "-O0" else "/O1" if opt in ("-O1", "-Os") else "/O2"
        return [cc, "/nologo", "/utf-8", "/std:c11", level,
                "/D_CRT_SECURE_NO_WARNINGS", "/Fo" + str(out.parent) + os.sep,
                "/Fe" + str(out), str(SRC), str(LZ4_C),
                "/link", "user32.lib", "gdi32.lib"]
    return [cc, "-std=c99", opt, str(SRC), str(LZ4_C), "-o", str(out)]


def needs_rebuild(out: Path) -> bool:
    """out 不存在、或比任一源文件旧，就需要重建。"""
    if not out.exists():
        return True
    t = out.stat().st_mtime
    return any(s.stat().st_mtime > t for s in [*sources(), HERE / "linux_syscalls.h"]
               if s.exists())


def build(out: Path = DEFAULT_OUT, opt: str = "-O2", *, stdout=None) -> Path:
    """编译并返回产物路径；失败抛 CalledProcessError。"""
    out.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(compile_argv(out, opt), check=True, stdout=stdout)
    return out


def ensure(out: Path = DEFAULT_OUT, opt: str = "-O2") -> Path:
    """需要时才编译；返回产物路径。"""
    if needs_rebuild(out):
        return build(out, opt)
    return out


def main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="编译 bf_run.exe（含 LZ4）")
    ap.add_argument("-o", "--output", default=str(DEFAULT_OUT))
    ap.add_argument("-O", "--opt", default="-O2")
    args = ap.parse_args(argv)
    out = build(Path(args.output), args.opt)
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
