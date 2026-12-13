#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_e2e.py —— 端到端测试：C 源码 → Brainfuck → 执行结果。

## 验证方式（不是自证）
每个用例：
1. 用**真实 gcc**（riscv-none-elf-gcc，rv32i）编译 C；
2. 用本项目 `stage2/rvasm.py` 汇编成镜像；
3. `stage2/rv32i_to_s1.py` → stage1；
4. **两条路各自执行**：
   a) stage1 参考解释器（`stage1/ref_s1.py`）
   b) `stage1/s1_to_bf.py` → 标准 BF → `build/bf_run.exe` 真实执行
5. 断言 a 与 b 的寄存器/输出**完全一致**，且等于 C 程序的期望值。

这样即使两条路都错，也必须错得一模一样才会漏过 —— 而期望值来自对 C 程序的
人工计算，所以这是一个真正的正确性测试。

用法：python tests/test_e2e.py
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "stage1"))
sys.path.insert(0, str(ROOT / "stage2"))

from bytebf import bytes_of                     # noqa: E402
from ref_s1 import run as ref_run               # noqa: E402
from rv32i_to_s1 import RV32Compiler            # noqa: E402
from s1_to_bf import translate                  # noqa: E402
import rvasm                                     # noqa: E402

TC = ROOT / "build" / "tc" / "x" / "xpack-riscv-none-elf-gcc-15.2.0-1" / "bin"
BF_RUN = ROOT / "build" / "bf_run.exe"

ok = fail = 0


def chk(name: str, cond: bool, extra: str = "") -> None:
    global ok, fail
    if cond:
        ok += 1
        print(f"  [PASS] {name}")
    else:
        fail += 1
        print(f"  [FAIL] {name}  {extra}")


def find_gcc() -> Path:
    cand = TC / "riscv-none-elf-gcc.exe"
    if cand.exists():
        return cand
    for n in ("riscv-none-elf-gcc", "riscv64-unknown-elf-gcc"):
        p = shutil.which(n)
        if p:
            return Path(p)
    raise SystemExit("找不到 RISC-V GCC")


def build_image(c_src: str, tmp: Path, entry: str,
                arch: str = "rv32i") -> tuple[bytes, dict]:
    """C → 镜像 + 符号表。"""
    c = tmp / "p.c"
    c.write_text(c_src, encoding="utf-8")
    s = tmp / "p.s"
    r = subprocess.run([str(find_gcc()), f"-march={arch}", "-mabi=ilp32", "-O2",
                        "-nostdlib", "-ffreestanding", "-mno-relax",
                        "-I", str(ROOT / "examples"),
                        "-S", "-o", str(s), str(c)],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    if r.returncode != 0:
        raise RuntimeError(f"gcc 失败: {r.stderr[:400]}")
    binp = tmp / "p.bin"
    symp = tmp / "p.json"
    rvasm.main([str(s), "-o", str(binp), "--sym", str(symp), "--entry", entry])
    meta = json.loads(symp.read_text(encoding="utf-8"))
    return binp.read_bytes(), meta.get("symbols", {})


def bf_run_state(bf_code: str, cells: list[int], tmp: Path,
                 limit: str = "3000000000") -> dict | None:
    """用真实 BF 解释器执行，返回指定 stage1 单元的值。"""
    p = tmp / "p.bf"
    tp = tmp / "p.tape"
    p.write_text(bf_code, encoding="utf-8")
    if tp.exists():
        tp.unlink()
    with open(tmp / "o.bin", "wb") as o, open(tmp / "e.txt", "wb") as e:
        try:
            r = subprocess.run([str(BF_RUN), "--quiet", "--max-tape", "600000",
                                "--max-steps", limit, "--dump-tape", str(tp),
                                str(p)],
                               stdout=o, stderr=e, timeout=600)
        except subprocess.TimeoutExpired:
            return None
    if not tp.exists() or r.returncode != 0:
        return None
    t = tp.read_bytes()
    return {c: sum(t[b] << (8 * i) for i, b in enumerate(bytes_of(c, 0)))
            for c in cells}


def check_program(name: str, c_src: str, entry: str, watch: dict[int, int],
                  arch: str = "rv32i", timeout_note: str = "",
                  bf_limit: str = "3000000000") -> None:
    """编译并双重验证一个 C 程序。watch: {stage1 cell: 期望值}"""
    tmp = Path(tempfile.mkdtemp(prefix="e2e_"))
    try:
        img, syms = build_image(c_src, tmp, entry, arch)
        addr = syms[entry]["addr"]
        comp = RV32Compiler(img, syms, addr)
        s1 = comp.gen()
        (tmp / "p.s1").write_text(s1, encoding="utf-8")

        # 路线 a：stage1 参考解释器
        ref = ref_run(s1, limit=5000000)
        ref_vals = {c: ref.tapes[0][c] for c in watch}

        # 路线 b：BF 真实执行
        bf = translate(s1)
        bf_vals = bf_run_state(bf, list(watch), tmp, limit=bf_limit)

        got_ref = {c: ref_vals[c] for c in watch}
        expect = watch
        chk(f"{name}: 参考解释器结果", got_ref == expect,
            f"got {got_ref}, expect {expect}")
        if bf_vals is None:
            chk(f"{name}: BF 执行 {timeout_note}", False, "超时/失败")
        else:
            chk(f"{name}: BF 与参考解释器一致", bf_vals == expect,
                f"got {bf_vals}, expect {expect}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- #
# 用例
# --------------------------------------------------------------------------- #
ARITH_C = """
int main_(void) {
    int a = 7, b = 5;
    int c = a + b;        /* 12 */
    int d = a - b;        /* 2  */
    int e = a & b;        /* 5  */
    int f = a | 8;        /* 15 */
    int g = a ^ b;        /* 2  */
    int h = a << 2;       /* 28 */
    int i = a >> 1;       /* 3  */
    int j = -(a);         /* -7 */
    return c + d + e + f + g + h + i + j;
}
"""

LOOP_C = """
int main_(void) {
    int s = 0, i;
    for (i = 0; i < 10; i = i + 1) { s = s + i; }
    return s;   /* 45 */
}
"""

CMP_C = """
int main_(void) {
    int a = 3, b = 9, r = 0;
    if (a < b) r = r + 1;
    if (a > b) r = r + 100;
    if (a == 3) r = r + 10;
    if (a != 3) r = r + 1000;
    r = r + (a <= b ? 1 : 0);
    r = r + (b >= a ? 1 : 0);
    return r;   /* 1 + 10 + 1 + 1 = 13 */
}
"""

MUL_C = """
int mul_(int a, int b) { return a * b; }
int main_(void) {
    int a = 6, b = 7;
    return mul_(a, b);      /* 42 */
}
"""

NESTED_C = """
int main_(void) {
    int s = 0, i, j;
    for (i = 0; i < 4; i = i + 1)
        for (j = 0; j < 3; j = j + 1)
            s = s + 1;
    return s;   /* 12 */
}
"""

# 递归：gcc 会把 `return fib(n-1)+fib(n-2)` 变成尾调用 `tail fib`，
# 于是 fib 的 `ret` 用的是 main 的 ra —— 这正好验证编译器设置的 ra 哨兵。
FIB_C = """
int fib(int n) { return n < 2 ? n : fib(n - 1) + fib(n - 2); }
int main_(void) { return fib(10); }   /* 55 */
"""

# 函数调用：多参数 + 返回值参与外层运算。
ADD3_C = """
int add3(int a, int b, int c) { return a + b + c; }
int main_(void) {
    int r = add3(1, 2, 3);
    return r * 2;   /* 12 */
}
"""

# ecall 输出：验证真实字节流，而不只是寄存器值。
PUTC_C = """
#include "vm_stdio.h"
int main_(void) {
    vm_putbyte('H'); vm_putbyte('i'); vm_putbyte('!'); vm_putbyte('\\n');
    return 0;
}
"""


def check_output(name: str, c_src: str, entry: str, expect_out: bytes,
                 arch: str = "rv32i") -> None:
    """编译一个会输出的 C 程序，走 stage1 与 BF 两条路比对字节流。"""
    tmp = Path(tempfile.mkdtemp(prefix="e2e_"))
    try:
        img, syms = build_image(c_src, tmp, entry, arch)
        comp = RV32Compiler(img, syms, syms[entry]["addr"])
        s1 = comp.gen()

        ref = ref_run(s1, limit=5000000)
        chk(f"{name}: 参考解释器输出", ref.out == expect_out,
            f"got {ref.out!r}, expect {expect_out!r}")

        bf = translate(s1)
        p = tmp / "p.bf"
        p.write_text(bf, encoding="utf-8")
        with open(tmp / "o.bin", "wb") as o, open(tmp / "e.txt", "wb") as e:
            try:
                r = subprocess.run([str(BF_RUN), "--quiet", "--max-tape", "600000",
                                    "--max-steps", "3000000000", str(p)],
                                   stdout=o, stderr=e, timeout=600)
                rc = r.returncode
            except subprocess.TimeoutExpired:
                rc = -1
        got = (tmp / "o.bin").read_bytes()
        chk(f"{name}: BF 真实输出", rc == 0 and got == expect_out,
            f"rc={rc} got {got!r}, expect {expect_out!r}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    if not BF_RUN.exists():
        print(f"找不到 {BF_RUN}，请先编译 stage0/bf_run.c")
        return 1
    print("=== 端到端：C → RV32I → stage1 → Brainfuck ===")
    # 返回值放在 x10（a0）
    check_program("算术/位运算", ARITH_C, "main_", {10: 12 + 2 + 5 + 15 + 2 + 28 + 3 - 7})
    check_program("for 循环", LOOP_C, "main_", {10: 45})
    check_program("比较/条件", CMP_C, "main_", {10: 13})
    check_program("嵌套循环", NESTED_C, "main_", {10: 12})
    check_program("函数调用+乘法(M扩展)", MUL_C, "main_", {10: 42}, arch="rv32im")
    check_program("递归 fib(10)", FIB_C, "main_", {10: 55},
                  bf_limit="300000000000")
    check_program("函数调用 add3*2", ADD3_C, "main_", {10: 12})
    check_output("ecall 输出", PUTC_C, "main_", b"Hi!\n")

    print()
    print("=" * 60)
    print(f"总计: {ok} 项通过, {fail} 项失败")
    if fail:
        return 1
    print("全部通过  =>  PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
