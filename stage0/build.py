#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stage0/build.py —— 编译 bfr 的唯一入口。

bfr 是 stage0/bfr 下的 Rust 工程（优化解释器 + JIT/AOT 后端），由 cargo 构建。
本脚本把产物复制到 build/bfr.exe，供测试、compiler.py 与手工运行复用。

用法：
    python stage0/build.py                 # 编到 build/bfr.exe
    python stage0/build.py -o path/to.exe  # 指到别处
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
BFR_DIR = HERE / "bfr"
DEFAULT_OUT = ROOT / "build" / ("bfr.exe" if os.name == "nt" else "bfr")
DEFAULT_OPT = "-O3"


def _profile(opt: str) -> str:
    return "debug" if opt == "-O0" else "release"


def _cargo_argv(opt: str) -> list[str]:
    cargo = os.environ.get("CARGO", "cargo")
    argv = [cargo, "build"]
    if _profile(opt) == "release":
        argv.append("--release")
    return argv


def _source_files() -> list[Path]:
    deps = [BFR_DIR / "Cargo.toml", BFR_DIR / "Cargo.lock", BFR_DIR / "build.rs"]
    deps += list((BFR_DIR / "src").rglob("*"))
    deps += list((HERE / "lzma").glob("*"))
    return [p for p in deps if p.is_file()]


def needs_rebuild(out: Path = DEFAULT_OUT, opt: str = DEFAULT_OPT) -> bool:
    """out 不存在、或比任一源文件旧，就需要重建。"""
    if not out.exists():
        return True
    t = out.stat().st_mtime
    return any(s.stat().st_mtime > t for s in _source_files())


def build(out: Path = DEFAULT_OUT, opt: str = DEFAULT_OPT, *, stdout=None) -> Path:
    """调用 cargo 构建并返回产物路径；失败抛 CalledProcessError。"""
    subprocess.run(_cargo_argv(opt), cwd=BFR_DIR, check=True, stdout=stdout)
    exe = "bfr.exe" if os.name == "nt" else "bfr"
    built = BFR_DIR / "target" / _profile(opt) / exe
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(built, out)
    return out


def ensure(out: Path = DEFAULT_OUT, opt: str = DEFAULT_OPT) -> Path:
    """需要时才编译；返回产物路径。"""
    if needs_rebuild(out, opt):
        return build(out, opt)
    return out


def main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="编译 bfr（cargo release 构建）")
    ap.add_argument("-o", "--output", default=str(DEFAULT_OUT))
    ap.add_argument("-O", "--opt", default=DEFAULT_OPT)
    args = ap.parse_args(argv)
    out = build(Path(args.output), args.opt)
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
