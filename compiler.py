#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""compiler.py —— 端到端 CLI：C 源码 → Brainfuck。

## 流水线

    C 源码  --(真实 gcc: riscv-none-elf-gcc -march=rv32i)-->  .s
    .s      --(stage2/rvasm.py)-->  平坦镜像 + 符号表
    镜像    --(stage2/rv32i_to_s1.py)-->  stage1 程序
    stage1  --(stage1/s1_to_bf.py)-->  标准 Brainfuck
    标准 BF --(stage0/bf_run.c)-->  真实执行

## 用法

    python compiler.py hello.c -o hello.bf
    python compiler.py --run hello.c          # 编译并直接运行
    python compiler.py --keep hello.c         # 保留中间文件

## 说明
本编译器支持的 C 子集由 **gcc -O2 生成的 RV32I 指令**决定。
`stage2/rv32i_to_s1.py` 实现了 RV32I 的算术/逻辑/移位/比较/分支/跳转/ecall。
栈和数组使用固定大小的 RAM，字符串和常量表由镜像只读节提供。
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "stage1"))
sys.path.insert(0, str(HERE / "stage2"))

# GCC 工具链位置（本项目自带）
TC = HERE / "build" / "tc" / "x" / "xpack-riscv-none-elf-gcc-15.2.0-1" / "bin"


def find_gcc() -> Path:
    """找到 riscv32 gcc。优先用项目自带的，其次查 PATH。"""
    cand = TC / "riscv-none-elf-gcc.exe"
    if cand.exists():
        return cand
    for name in ("riscv-none-elf-gcc", "riscv64-unknown-elf-gcc",
                 "riscv32-esp-elf-gcc"):
        p = shutil.which(name)
        if p:
            return Path(p)
    raise SystemExit(
        "找不到 RISC-V GCC。请把 xpack 工具链解压到 build/tc/x/，"
        "或把 riscv-none-elf-gcc 加入 PATH。")


def compile_c_to_asm(c_path: Path, s_path: Path) -> None:
    gcc = find_gcc()
    cmd = [str(gcc), "-march=rv32i", "-mabi=ilp32", "-O2",
           "-nostdlib", "-ffreestanding", "-mno-relax",
           "-S", "-o", str(s_path), str(c_path)]
    r = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise SystemExit(f"gcc 失败:\n{r.stdout}\n{r.stderr}")


def asm_to_image(s_path: Path, bin_path: Path, sym_path: Path,
                 entry: str) -> None:
    import rvasm
    from contextlib import redirect_stdout
    with redirect_stdout(sys.stderr):
        rc = rvasm.main([str(s_path), "-o", str(bin_path), "--sym", str(sym_path),
                         "--entry", entry])
    if rc:
        raise SystemExit(rc)


def image_to_stage1(bin_path: Path, sym_path: Path, s1_path: Path,
                    entry: str) -> None:
    from rv32i_to_s1 import RV32Compiler, LowerError
    image = bin_path.read_bytes()
    meta = {}
    if sym_path.exists():
        meta = __import__("json").loads(sym_path.read_text(encoding="utf-8"))
    entry_addr = 0
    syms = meta.get("symbols", {})
    if entry in syms:
        entry_addr = syms[entry]["addr"]
    elif meta.get("entry_addr"):
        entry_addr = meta["entry_addr"]
    comp = RV32Compiler(image, syms, entry_addr, sections=meta.get("sections"))
    code = comp.gen()
    s1_path.write_text(code, encoding="utf-8")
    if comp.warnings:
        for w in comp.warnings[:10]:
            print(f"[stage2] 警告: {w}", file=sys.stderr)


def stage1_to_bf(s1_path: Path, bf_path: Path) -> None:
    from s1_to_bf import Translator, LowerError
    src = s1_path.read_text(encoding="utf-8")
    tr = Translator()
    code = tr.run(src)
    bf_path.write_text(code, encoding="utf-8")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="C → Brainfuck 编译器")
    ap.add_argument("source", help="C 源文件")
    ap.add_argument("-o", "--output", help="输出 .bf 文件")
    ap.add_argument("--run", action="store_true", help="编译后直接运行")
    ap.add_argument("--keep", action="store_true", help="保留中间文件")
    ap.add_argument("--entry", default="_start", help="入口符号（默认 _start）")
    ap.add_argument("--max-steps", default="0",
                    help="运行时步数上限（默认 0，不限）")
    args = ap.parse_args(argv)

    src = Path(args.source)
    if not src.exists():
        print(f"找不到源文件 {src}", file=sys.stderr)
        return 2

    if args.keep:
        tmpdir = src.parent / (src.stem + "_build")
        tmpdir.mkdir(exist_ok=True)
    else:
        tmpdir = Path(tempfile.mkdtemp(prefix="bfvmn_"))
    try:
        s_path = tmpdir / "prog.s"
        bin_path = tmpdir / "prog.bin"
        sym_path = tmpdir / "prog.sym.json"
        s1_path = tmpdir / "prog.s1"
        bf_path = Path(args.output) if args.output else (tmpdir / "prog.bf")

        print(f"[1/4] gcc 编译 {src.name} → {s_path.name}", file=sys.stderr)
        compile_c_to_asm(src, s_path)
        print(f"[2/4] 汇编 → 镜像", file=sys.stderr)
        asm_to_image(s_path, bin_path, sym_path, args.entry)
        print(f"[3/4] RV32I → stage1", file=sys.stderr)
        image_to_stage1(bin_path, sym_path, s1_path, args.entry)
        print(f"[4/4] stage1 → Brainfuck", file=sys.stderr)
        stage1_to_bf(s1_path, bf_path)
        size = bf_path.stat().st_size
        print(f"[ok] {bf_path}  ({size} 字节)", file=sys.stderr)

        if args.output and not args.run:
            print(bf_path)

        if args.run:
            runner = HERE / "build" / "bf_run.exe"
            runner_src = HERE / "stage0" / "bf_run.c"
            if not runner.exists() or runner.stat().st_mtime < runner_src.stat().st_mtime:
                # A running Windows executable cannot be replaced. Build locally
                # so a stale runner cannot change stdin or step semantics.
                gcc = shutil.which("gcc")
                if not gcc:
                    print("请用宿主机 GCC 编译 stage0/bf_run.c 到 build/bf_run.exe",
                          file=sys.stderr)
                    return 1
                runner = tmpdir / "bf_run.exe"
                subprocess.run([gcc, "-std=c99", "-O3", str(runner_src),
                                "-o", str(runner)], check=True)
            r = subprocess.run([str(runner), "--max-steps", args.max_steps,
                                str(bf_path)])
            return r.returncode
        return 0
    finally:
        if not args.keep:
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
