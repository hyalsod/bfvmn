#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stage0/build.py —— 编译 bf_run.exe 的唯一入口。

bf_run 的实现按职责放在 stage0/runner/ 的多个实现片段中，由 bf_run.c 统一
装配。它还依赖 stage0/lzma/ 里的 LZMA 解码器（7-Zip LZMA SDK）。把命令行
集中在这里，测试与 compiler.py 都从这里取，就不会出现「某处忘了加
LzmaDec.c 导致链接失败」这种事了。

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
LZMA_DIR = HERE / "lzma"
LZMA_C = LZMA_DIR / "LzmaDec.c"
DEFAULT_OUT = ROOT / "build" / "bf_run.exe"
DEFAULT_OPT = "-O3"


def sources() -> list[Path]:
    """bf_run 需要的所有 .c 文件。"""
    return [SRC, LZMA_C]


def compile_argv(out: Path, opt: str = DEFAULT_OPT) -> list[str]:
    """返回编译 bf_run 的完整 argv（供测试/工具复用）。"""
    # cmd 的 `set BFVMN_CC=cl && ...` 会把分隔符前的空格带进值里。
    # 去掉首尾空格，避免 `cl ` 被误判成 GCC 风格命令行。
    cc = os.environ.get("BFVMN_CC", "gcc").strip()
    if Path(cc).name.lower() in ("cl", "cl.exe"):
        level = "/Od" if opt == "-O0" else "/O1" if opt in ("-O1", "-Os") else "/O2"
        return [cc, "/nologo", "/utf-8", "/std:c11", level,
                "/D_CRT_SECURE_NO_WARNINGS", "/Fo" + str(out.parent) + os.sep,
                "/Fe" + str(out), str(SRC), str(LZMA_C),
                "/link", "user32.lib", "gdi32.lib", "ws2_32.lib"]
    return [cc, "-std=c99", opt, str(SRC), str(LZMA_C), "-o", str(out),
            *(["-lws2_32"] if os.name == "nt" else [])]


def needs_rebuild(out: Path) -> bool:
    """out 不存在、或比任一源文件/头文件旧，就需要重建。"""
    if not out.exists():
        return True
    t = out.stat().st_mtime
    deps = [SRC, HERE / "linux_syscalls.h", HERE / "linux_sockets.h",
            *((HERE / "runner").rglob("*")), *LZMA_DIR.glob("*")]
    return any(s.exists() and s.stat().st_mtime > t for s in deps)


def build(out: Path = DEFAULT_OUT, opt: str = DEFAULT_OPT, *, stdout=None) -> Path:
    """编译并返回产物路径；失败抛 CalledProcessError。"""
    out.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(compile_argv(out, opt), check=True, stdout=stdout)
    return out


def ensure(out: Path = DEFAULT_OUT, opt: str = DEFAULT_OPT) -> Path:
    """需要时才编译；返回产物路径。"""
    if needs_rebuild(out):
        return build(out, opt)
    return out


def main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="编译 bf_run.exe（含 LZMA 解码器）")
    ap.add_argument("-o", "--output", default=str(DEFAULT_OUT))
    ap.add_argument("-O", "--opt", default=DEFAULT_OPT)
    args = ap.parse_args(argv)
    out = build(Path(args.output), args.opt)
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
