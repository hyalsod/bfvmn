#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""compiler.py —— 端到端 CLI：C 源码 → Brainfuck。

## 流水线

    C 源码  --(真实 gcc: riscv-none-elf-gcc -march=rv32i / rv32im)-->  .s
    .s      --(stage2/rvasm.py)-->  平坦镜像 + 符号表
    镜像    --(stage2/rv32i_to_s1.py)-->  stage1 程序
    stage1  --(stage1/s1_to_bf.py)-->  标准 Brainfuck
    标准 BF --(stage0/bf_run.c)-->  真实执行

## 用法

    python compiler.py hello.c -o hello.bf
    python compiler.py --run hello.c          # 编译并直接运行
    python compiler.py --arch rv32im --run hello.c  # 启用 M 扩展
    python compiler.py --keep hello.c         # 保留中间文件
    python compiler.py --asm-heatmap hello.c  # 汇编级热力映射 + HTML 报告
    python compiler.py --explain hello.c      # BF 编译解释 HTML（不运行）

## 说明
本编译器支持的 C 子集由 **gcc -O2 生成的 RV32I 指令**决定。
`stage2/rv32i_to_s1.py` 实现了 RV32I 的算术/逻辑/移位/比较/分支/跳转/ecall。
栈使用可配置大小的 RAM，镜像中的数据节按其属性映射到地址空间。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "stage1"))
sys.path.insert(0, str(HERE / "stage2"))

# GCC 工具链位置（本项目自带）
TC = HERE / "build" / "tc" / "x" / "xpack-riscv-none-elf-gcc-15.2.0-1" / "bin"


def ram_size(value: str) -> int:
    try:
        size = int(value, 0)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("RAM 大小必须是整数") from exc
    if size < 64 or size % 4:
        raise argparse.ArgumentTypeError("RAM 大小必须至少为 64 字节，且是 4 的倍数")
    return size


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


def compile_c_to_asm(c_path: Path, s_path: Path, arch: str = "rv32i",
                     linux_syscalls: bool = False) -> None:
    gcc = find_gcc()
    cmd = [str(gcc), f"-march={arch}", "-mabi=ilp32", "-O2",
           "-nostdlib", "-ffreestanding", "-mno-relax"]
    if linux_syscalls:
        cmd.append("-DBFVMN_LINUX_SYSCALLS=1")
    cmd.extend(["-S", "-o", str(s_path), str(c_path), "-lgcc"])
    r = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise SystemExit(f"gcc 失败:\n{r.stdout}\n{r.stderr}")


def asm_to_image(s_path: Path, bin_path: Path, sym_path: Path,
                 entry: str | None) -> None:
    import rvasm
    from contextlib import redirect_stdout
    with redirect_stdout(sys.stderr):
        rc = rvasm.main([str(s_path), "-o", str(bin_path), "--sym", str(sym_path),
                         "--entry", entry if entry is not None else ""])
    if rc:
        raise SystemExit(rc)


def resolve_entry(meta: dict, requested: str | None) -> tuple[str, int]:
    """Resolve an explicit entry or select the first available conventional one."""
    symbols = meta.get("symbols", {})
    candidates = (requested,) if requested is not None else ("_start", "main", "main_")
    name = next((name for name in candidates if name in symbols), None)
    if name is None:
        if requested is not None:
            raise SystemExit(f"入口符号 {requested!r} 未定义；请用 --entry 指定已定义的函数")
        raise SystemExit("找不到入口符号（已查找 _start、main、main_）；请用 --entry 指定函数")
    addr = symbols[name]["addr"]
    sections = meta.get("sections", {})
    if addr % 4 or (sections and not any(
        "x" in (sec.get("flags") or "") and sec["addr"] <= addr
        and addr + 4 <= sec["addr"] + sec["size"] for sec in sections.values()
    )):
        raise SystemExit(f"入口符号 {name!r}（0x{addr:08x}）不在对齐的可执行代码中")
    return name, addr


def image_to_stage1(bin_path: Path, sym_path: Path, s1_path: Path,
                    entry: str | None, ram_bytes: int | None = None,
                    linux_syscalls: bool = False) -> list[str]:
    from rv32i_to_s1 import RV32Compiler, LowerError
    image = bin_path.read_bytes()
    meta = {}
    if sym_path.exists():
        meta = __import__("json").loads(sym_path.read_text(encoding="utf-8"))
    syms = meta.get("symbols", {})
    entry_name, entry_addr = resolve_entry(meta, entry)
    if entry is None:
        print(f"[entry] 自动选择 {entry_name} @ 0x{entry_addr:08x}", file=sys.stderr)
    comp = RV32Compiler(image, syms, entry_addr, base=meta.get("base", 0),
                        sections=meta.get("sections"), ram_bytes=ram_bytes,
                        linux_syscalls=linux_syscalls)
    code = comp.gen()
    s1_path.write_text(code, encoding="utf-8")
    if comp.warnings:
        for w in comp.warnings[:10]:
            print(f"[stage2] 警告: {w}", file=sys.stderr)
    return list(comp.line_owners)


def stage1_to_bf(s1_path: Path, bf_path: Path | None,
                 line_owners: list[str] | None = None,
                 segments_out: list[tuple[int, int, str]] | None = None,
                 explain: bool = False,
                 details_out: list[dict] | None = None) -> str:
    """stage1 → 标准 BF 文本。bf_path 为 None 时**不落盘**，只在内存里返回。"""
    from s1_to_bf import Translator, LowerError
    src = s1_path.read_text(encoding="utf-8")
    tr = Translator(line_owners=line_owners, explain=explain)
    code = tr.run(src)
    if segments_out is not None:
        segments_out.extend(tr.segments)
    if details_out is not None:
        details_out.extend(tr.details)
    if bf_path is not None:
        bf_path.write_text(code, encoding="utf-8")
    return code


def stage1_to_bfc(s1_path: Path, bfc_path: Path,
                  line_owners: list[str] | None = None,
                  segments_out: list[tuple[int, int, str]] | None = None,
                  explain: bool = False,
                  details_out: list[dict] | None = None,
                  probe=None) -> tuple[int, int]:
    """stage1 → BF 文本流 → .bfc：流式翻译 + 流式 LZMA 压缩。

    后台线程压缩上一块 BF 字节，Translator 同时生成下一块。
    压缩输出收集在内存，最后一次性写盘。
    返回 (原始 BF 字节数, .bfc 字节数)。
    ``probe`` 非空时每个未压缩字节块先交给它（编译解释统计字符用）。
    """
    from s1_to_bf import Translator
    sys.path.insert(0, str(HERE / "stage0"))
    import bfc

    src = s1_path.read_text(encoding="utf-8")
    comp = bfc.Compressor()
    pending = None
    with ThreadPoolExecutor(max_workers=1) as pool:

        def sink(chunk):
            nonlocal pending
            if pending is not None:
                pending.result()
            if probe is not None:
                probe(chunk)
            pending = pool.submit(comp.write, chunk)

        tr = Translator(sink=sink, line_owners=line_owners, explain=explain)
        raw = tr.stream(src)
        if pending is not None:
            pending.result()
    if segments_out is not None:
        segments_out.extend(tr.segments)
    if details_out is not None:
        details_out.extend(tr.details)
    blob = comp.finish()
    bfc_path.write_bytes(blob)
    return raw, len(blob)


def bf_text_to_bfc(code: str, bfc_path: Path) -> tuple[int, int]:
    """把内存里的 BF 文本直接压成 .bfc（整份文本过一遍 LZMA，格式见 bf_run.c 第六节）。

    bf_run 直接执行 .bfc，所以压缩对使用者是透明的：体积更小，语义与步数
    完全一致。返回 (原始字节数, 压缩后字节数)。
    """
    sys.path.insert(0, str(HERE / "stage0"))
    import bfc
    data = code.encode("utf-8") if isinstance(code, str) else bytes(code)
    blob = bfc.compress_bytes(data)
    bfc_path.write_bytes(blob)
    return len(data), len(blob)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="C → Brainfuck 编译器")
    ap.add_argument("source", help="C 源文件")
    ap.add_argument("-o", "--output",
                    help="输出文件（.bfc 压缩 / .bf 未压缩；扩展名可省）")
    ap.add_argument("--run", action="store_true", help="编译后直接运行")
    ap.add_argument("--keep", action="store_true", help="保留中间文件")
    ap.add_argument("--entry", default=None,
                    help="入口符号（默认依次查找 _start、main、main_）")
    ap.add_argument("--arch", choices=("rv32i", "rv32im"), default="rv32i",
                    help="GCC 目标架构（默认 rv32i）")
    ap.add_argument("--linux-syscalls", action="store_true",
                    help="将 ecall 按 Linux RV32 ABI 编译为 BFSC1 输入输出")
    ap.add_argument("--max-steps", default="0",
                    help="运行时步数上限（默认 0，不限）")
    ap.add_argument("--ram-bytes", type=ram_size, default=None,
                    help="栈和工作区大小，至少 64 且为 4 的倍数（默认 256）")
    ap.add_argument("--no-compress", action="store_true",
                    help="输出未压缩的 .bf（默认输出 .bfc，体积小几百倍）")
    ap.add_argument("--asm-heatmap", action="store_true",
                    help="汇编级代码热力图：记录汇编指令与 BF 区间的确定性映射，"
                         "运行程序并生成自包含 HTML 报告（隐含 --run）")
    ap.add_argument("--asm-heatmap-dir", default=None,
                    help="--asm-heatmap 输出目录（默认 <输出程序名>_heatmap/）")
    ap.add_argument("--explain", action="store_true",
                    help="生成 BF 编译解释 HTML：逐段说明编译出的 BF 每一部分"
                         "对应哪些汇编指令、stage1 微指令与功能（不运行程序）")
    ap.add_argument("--explain-out", default=None,
                    help="--explain 输出的 HTML 路径（默认 <输出程序名>_explain.html）")
    args = ap.parse_args(argv)
    if args.asm_heatmap_dir and not args.asm_heatmap:
        ap.error("--asm-heatmap-dir requires --asm-heatmap")
    if args.explain_out and not args.explain:
        ap.error("--explain-out requires --explain")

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

        # 输出策略：**默认压缩**，只有显式 --no-compress（或 -o 明确要 .bf）
        # 才产出未压缩的 BF 文本。
        #
        # 未压缩产物动辄几百 MB，几乎没有理由默认生成它；而 .bfc 体积小几百倍、
        # bf_run 直接能跑，语义与步数完全一致。所以把「大文件」变成需要主动
        # 要求的例外，而不是默认行为。
        #
        # 关键：压缩路径下 BF 文本全程留在内存，绝不先落盘再读回来压。
        explicit_bf = (args.output is not None
                       and Path(args.output).suffix.lower() == ".bf")
        want_bfc = not args.no_compress and not explicit_bf

        if want_bfc:
            if args.output:
                out = Path(args.output)
                bfc_path = out if out.suffix.lower() == ".bfc" else \
                    out.with_name(out.name + ".bfc")
            else:
                bfc_path = src.with_suffix(".bfc")
            bf_path = None
        else:
            if args.output:
                out = Path(args.output)
                bf_path = out if out.suffix.lower() == ".bf" else \
                    out.with_name(out.name + ".bf")
            else:
                bf_path = src.with_suffix(".bf")
            bfc_path = None

        print(f"[1/4] gcc 编译 {src.name} → {s_path.name}", file=sys.stderr)
        compile_c_to_asm(src, s_path, args.arch, args.linux_syscalls)
        print(f"[2/4] 汇编 → 镜像", file=sys.stderr)
        asm_to_image(s_path, bin_path, sym_path, args.entry)
        print(f"[3/4] RV32I → stage1", file=sys.stderr)
        line_owners = image_to_stage1(bin_path, sym_path, s1_path, args.entry,
                                      args.ram_bytes, args.linux_syscalls)
        segments: list[tuple[int, int, str]] = []
        details: list[dict] = []
        want_map = args.asm_heatmap or args.explain
        map_owners = line_owners if want_map else None
        map_segments = segments if want_map else None
        map_details = details if args.explain else None

        bf_counts = ({ch: 0 for ch in "+-<>[].,"}
                     if args.explain else None)
        probe = None
        if bf_counts is not None:
            pairs = [(ch, ch.encode("ascii")) for ch in bf_counts]

            def probe(chunk):
                for ch, enc in pairs:
                    bf_counts[ch] += chunk.count(enc)

        prog_path = bfc_path if want_bfc else bf_path

        if want_bfc:
            print(f"[4/4] stage1 → Brainfuck → .bfc (流式翻译与压缩并行)", file=sys.stderr)
            raw, comp = stage1_to_bfc(
                s1_path, bfc_path, map_owners, map_segments,
                explain=args.explain, details_out=map_details,
                probe=probe)
            ratio = (comp / raw * 100.0) if raw else 0.0
            print(f"[ok] {bfc_path}  ({comp} 字节, {ratio:.3f}%"
                  f"{', x%.1f' % (raw / comp) if comp else ''})", file=sys.stderr)
        else:
            print(f"[4/4] stage1 → Brainfuck", file=sys.stderr)
            bf_text = stage1_to_bf(
                s1_path, bf_path, map_owners, map_segments,
                explain=args.explain, details_out=map_details)
            if bf_counts is not None:
                for ch in bf_counts:
                    bf_counts[ch] = bf_text.count(ch)
            raw = bf_path.stat().st_size
            print(f"[ok] {bf_path}  ({raw} 字节)", file=sys.stderr)

        if args.output and not args.run and not args.asm_heatmap:
            print(bfc_path if want_bfc else bf_path)

        meta = None
        entry_name = None
        if args.explain or args.asm_heatmap:
            meta = json.loads(sym_path.read_text(encoding="utf-8"))
            entry_name, _entry_addr = resolve_entry(meta, args.entry)

        if args.explain:
            import bf_explain as BE
            if args.explain_out:
                explain_path = Path(args.explain_out)
            else:
                explain_path = prog_path.with_name(
                    prog_path.stem + "_explain.html")
            s1_lines = s1_path.read_text(encoding="utf-8").splitlines()
            report = BE.write_explain(
                out_path=explain_path, source=src, program=prog_path,
                entry=entry_name, arch=args.arch,
                ram_bytes=(args.ram_bytes if args.ram_bytes is not None else 256),
                linux_syscalls=args.linux_syscalls,
                bf_commands=raw, bf_counts=bf_counts,
                compressed_size=(comp if want_bfc else None),
                segments=segments, details=details,
                instructions=meta.get("instructions", []),
                symbols=meta.get("symbols", {}),
                sections=meta.get("sections"), s1_lines=s1_lines)
            print(f"[explain] BF 编译解释: {report}  "
                  f"({len(segments)} 个片段)", file=sys.stderr)

        if args.run or args.asm_heatmap:
            sys.path.insert(0, str(HERE / "stage0"))
            import build as bfbuild

            runner = HERE / "build" / "bf_run.exe"
            if bfbuild.needs_rebuild(runner):
                # 正在运行的 Windows 可执行文件无法被替换，所以退到临时目录
                # 编一份，避免拿到「旧构建 + 新语义」这种最难查的组合。
                cc = os.environ.get("BFVMN_CC", "gcc")
                if not shutil.which(cc):
                    print("请用宿主机 C 编译器构建 bf_run（见 stage0/build.py）",
                          file=sys.stderr)
                    return 1
                runner = tmpdir / "bf_run.exe"
                bfbuild.build(runner, opt="-O3", stdout=sys.stderr)
            cmd = [str(runner), "--max-steps", args.max_steps]
            if args.linux_syscalls:
                cmd.append("--linux-syscalls")

            if not args.asm_heatmap:
                r = subprocess.run([*cmd, str(prog_path)])
                return r.returncode

            # ---- 汇编级代码热力图：确定性映射 + 运行采集 + HTML 报告 ----
            import asm_heatmap as AH
            map_entries, regions, rows = AH.build_mapping(
                segments, raw, meta.get("instructions", []),
                meta.get("symbols", {}), meta.get("sections"))
            if args.asm_heatmap_dir:
                out_dir = Path(args.asm_heatmap_dir)
            else:
                out_dir = prog_path.with_name(prog_path.stem + "_heatmap")
            out_dir.mkdir(parents=True, exist_ok=True)
            map_path = out_dir / "region_map.tsv"
            counts_path = out_dir / "region_counts.tsv"
            AH.write_region_map(map_path, map_entries)
            print(f"[asm-heatmap] 映射完成: {len(regions)} 个区域 / "
                  f"{len(segments)} 段 BF 区间", file=sys.stderr)
            print(f"[asm-heatmap] 运行并采集执行次数 ...", file=sys.stderr)
            run_cmd = [*cmd, "--quiet", "--stats-json",
                       "--heatmap-region-map", str(map_path),
                       "--heatmap-region-data", str(counts_path),
                       str(prog_path)]
            r = subprocess.run(run_cmd, stderr=subprocess.PIPE, text=True,
                               encoding="utf-8", errors="replace")
            stats: dict = {}
            for line in reversed((r.stderr or "").splitlines()):
                line = line.strip()
                if line.startswith("{"):
                    try:
                        stats = json.loads(line)
                        break
                    except ValueError:
                        pass
            if r.returncode != 0 or not counts_path.exists():
                if r.stderr:
                    print(r.stderr, end="", file=sys.stderr)
                elif not counts_path.exists():
                    print("[asm-heatmap] 错误: 未生成区域计数文件", file=sys.stderr)
                return r.returncode or 1
            counts, _total = AH.read_region_counts(counts_path)
            model = AH.build_model(src, prog_path, entry_name, raw, stats,
                                   rows, regions, counts)
            report = AH.write_report(out_dir, model, asm_path=s_path)
            print(f"[asm-heatmap] 报告: {report}", file=sys.stderr)
            print(f"[asm-heatmap] 明细: {out_dir / 'asm_heatmap.json'} / "
                  f"region_map.tsv / region_counts.tsv", file=sys.stderr)
            return r.returncode
        return 0
    finally:
        if not args.keep:
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
