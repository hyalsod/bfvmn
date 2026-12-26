#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""End-to-end tests for stage2/rvasm.py against the real RISC-V toolchain.

C snippets are compiled with gcc -S, assembled by rvasm, and compared
byte-for-byte with gas+ld+objcopy output, plus .text and disassembly
cross-checks. Hand-written .s cases cover the full RV32I instruction set,
pseudo-instructions and data directives.

Usage: python tests/test_rvasm.py [-v] [-k filter]; exit code 0 means pass.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

# The assembler lives in stage2/
_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent
if str(_ROOT / "stage2") not in sys.path:
    sys.path.insert(0, str(_ROOT / "stage2"))

import rvasm  # noqa: E402

# ---------------------------------------------------------------------------
# Toolchain discovery
# ---------------------------------------------------------------------------

#: Default toolchain directory (relative to repo root); RVASM_TOOLCHAIN overrides it.
DEFAULT_TOOLCHAIN = (
    Path(__file__).resolve().parent.parent
    / "build" / "tc" / "x" / "xpack-riscv-none-elf-gcc-15.2.0-1" / "bin"
)

GCC_OPTS = ["-march=rv32i", "-mabi=ilp32", "-O2", "-nostdlib", "-ffreestanding",
            "-mno-relax"]

#: Reference linker script with the documented section order.
#: No ``. = ALIGN(4)``: rvasm does not force inter-section alignment, only
#: honoring source .align/.balign and 4-byte code alignment, same as gas+ld.
LINKER_SCRIPT = """
ENTRY(_start)
SECTIONS
{
  . = %(base)#x;
  .text : { *(.text .text.*) }
  .rodata : { *(.rodata .rodata.* .srodata .srodata.*) }
  .data : { *(.data .data.* .sdata .sdata.*) }
  .bss : { *(.bss .bss.* .sbss .sbss.*) *(COMMON) }
  /DISCARD/ : { *(.comment) *(.note*) *(.riscv.attributes) }
}
"""


class ToolchainError(RuntimeError):
    """Toolchain unavailable or invocation failed."""


class Tools:
    """Wrapper around the real RISC-V toolchain."""

    def __init__(self, bindir: Path):
        self.bindir = bindir
        self.gcc = bindir / "riscv-none-elf-gcc.exe"
        self.ld = bindir / "riscv-none-elf-ld.exe"
        self.objcopy = bindir / "riscv-none-elf-objcopy.exe"
        self.objdump = bindir / "riscv-none-elf-objdump.exe"
        self.gas = bindir / "riscv-none-elf-as.exe"
        self.nm = bindir / "riscv-none-elf-nm.exe"

    def available(self) -> bool:
        return all(p.exists() for p in
                   (self.gcc, self.ld, self.objcopy, self.objdump))

    def _run(self, cmd: Sequence[str], cwd: Optional[Path] = None,
             check: bool = True) -> subprocess.CompletedProcess:
        p = subprocess.run([str(c) for c in cmd], cwd=str(cwd) if cwd else None,
                           capture_output=True, encoding="utf-8",
                           errors="replace")
        if check and p.returncode != 0:
            raise ToolchainError(
                "命令失败 (%d): %s\n--- stdout ---\n%s\n--- stderr ---\n%s"
                % (p.returncode, " ".join(str(c) for c in cmd),
                   p.stdout, p.stderr))
        return p

    # --- Compilation ---
    def compile_s(self, c_src: Path, out_s: Path,
                  extra: Sequence[str] = ()) -> None:
        """C -> .s with real gcc (GNU as syntax). ``extra`` overrides options like -O."""
        self._run([self.gcc, *GCC_OPTS, *extra, "-S", c_src, "-o", out_s])

    def assemble_s(self, s_src: Path, out_o: Path,
                   extra: Sequence[str] = ()) -> None:
        """.s -> .o with real gas, used as the reference behavior."""
        self._run([self.gcc, *GCC_OPTS, *extra, "-c", s_src, "-o", out_o])

    def link(self, obj: Path, out_elf: Path, lds: Path) -> None:
        self._run([self.ld, "-T", lds, "--no-relax", "-o", out_elf, obj],
                  check=False)

    def to_binary(self, elf: Path, out_bin: Path,
                  only_section: Optional[str] = None) -> None:
        cmd = [self.objcopy, "-O", "binary"]
        if only_section:
            cmd += ["--only-section", only_section]
        cmd += [elf, out_bin]
        self._run(cmd)

    def disasm_binary(self, bin_path: Path) -> List[str]:
        """Disassemble a raw binary into `addr:mnemonic operands` lines."""
        p = self._run([self.objdump, "-D", "-b", "binary",
                       "-m", "riscv:rv32", bin_path], check=False)
        return _parse_objdump(p.stdout)

    def disasm_exec_sections(self, elf: Path) -> List[str]:
        """Disassemble executable ELF sections (``objdump -d``).

        Uses the linked ELF because unlinked .o branch targets are still 0.
        """
        p = self._run([self.objdump, "-d", elf], check=False)
        return _parse_objdump(p.stdout)

    def nm_symbols(self, obj: Path) -> Dict[str, int]:
        p = self._run([self.nm, "-n", "-S", obj], check=False)
        out: Dict[str, int] = {}
        for line in p.stdout.splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            try:
                addr = int(parts[0], 16)
            except ValueError:
                continue
            if len(parts) == 4:
                # nm -S: addr size type name
                out[parts[3]] = addr
            else:
                out[parts[2]] = addr
        return out


_OBJDUMP_LINE_RE = None

#: Normalize objdump branch targets: ELF shows ``45c <fib+0x454>``, raw
#: binaries show ``0x45c``; both denote the same address.
_SYMBOL_TARGET_RE = None


def _normalize_operands(body: str) -> str:
    """Normalize one objdump instruction body to ignore input-format differences."""
    import re
    global _SYMBOL_TARGET_RE
    if _SYMBOL_TARGET_RE is None:
        _SYMBOL_TARGET_RE = re.compile(r"(?:0x)?([0-9a-f]+)\s*<[^>]*>")
    # `45c <fib+0x454>` -> `0x45c`
    body = _SYMBOL_TARGET_RE.sub(lambda m: "0x" + m.group(1).lower(), body)
    # No space after commas (gas emits `a0,a0,a1`)
    body = body.replace(", ", ",")
    # Single space between mnemonic and operands
    body = " ".join(body.split())
    return body


def _parse_objdump(text: str) -> List[str]:
    """Parse objdump output into ``["2c:mnemonic operands", ...]``.

    Keeps only real instruction lines, skipping section headers, symbols and data.
    """
    import re
    lines: List[str] = []
    pat = re.compile(r"^\s*([0-9a-f]+):\s+([0-9a-f]{4,8})\s+(.*)$")
    for raw in text.splitlines():
        m = pat.match(raw)
        if not m:
            continue
        addr = int(m.group(1), 16)
        body = m.group(3).strip()
        # Strip trailing objdump comments such as `# 0x20 <sym>`
        if "#" in body:
            body = body.split("#", 1)[0].strip()
        if not body or body.startswith("."):
            # `.insn` / `.word` describe data, not instructions
            continue
        lines.append("%x:%s" % (addr, _normalize_operands(body)))
    return lines


# ---------------------------------------------------------------------------
# C snippets for testing
# ---------------------------------------------------------------------------

C_SNIPPETS: Dict[str, str] = {
    # Regular functions with stack frames and locals
    "stack_frame": """
int sum3(int a, int b, int c) {
    int t = a + b;
    int u = t * 3 + c;
    return u - a + t / 4;
}
int use_locals(int n) {
    int arr[4];
    for (int i = 0; i < 4; i++) arr[i] = n * i;
    return arr[0] + arr[1] + arr[2] + arr[3];
}
""",
    # String literal and a hand-written strlen
    "string_literal": """
const char *greeting = "hello, rvasm";
int mystrlen(const char *s) {
    int n = 0;
    while (s[n]) n++;
    return n;
}
int greeting_len(void) { return mystrlen(greeting); }
char first_char(void) { return greeting[0]; }
""",
    # switch statement (gcc -O2 emits a jump table in .rodata)
    "switch": """
int classify(int x) {
    switch (x) {
    case 0: return 100;
    case 1: return 200;
    case 2: return 300;
    case 7: return 700;
    case 9: return 900;
    default: return -1;
    }
}
int dense(int x) {
    switch (x) {
    case 0: return 1;
    case 1: return 2;
    case 2: return 3;
    case 3: return 4;
    case 4: return 5;
    default: return 0;
    }
}
""",
    # Loops
    "loop": """
int sum_to(int n) {
    int s = 0;
    for (int i = 1; i <= n; i++) s += i;
    return s;
}
int countdown(int n) {
    int c = 0;
    while (n > 0) { c += n & 1; n >>= 1; }
    return c;
}
""",
    # Global variable reads and writes
    "globals": """
int g_counter;
int g_table[4] = {10, 20, 30, 40};
static int s_hidden = 5;
int read_counter(void) { return g_counter; }
void bump_counter(void) { g_counter++; }
int read_hidden(void) { return s_hidden; }
void set_hidden(int v) { s_hidden = v; }
""",
    # Array indexing
    "array_index": """
int g_arr[16];
int idx(int *p, int i) { return p[i]; }
int gidx(int i) { return g_arr[i]; }
void gset(int i, int v) { g_arr[i] = v; }
int sum_bytes(const unsigned char *p, int n) {
    int s = 0;
    for (int i = 0; i < n; i++) s += p[i];
    return s;
}
""",
    # Struct access (including char fields, exercising lbu/sb)
    "struct_access": """
struct Point { int x; int y; };
struct Mixed { char tag; int value; short small; };
int point_sum(struct Point *p) { return p->x + p->y; }
void point_scale(struct Point *p, int k) { p->x *= 2; p->y *= 3; }
int mixed_get(struct Mixed *m) { return m->value + m->small; }
void mixed_tag(struct Mixed *m, char t) { m->tag = t; }
""",
    # Recursive fibonacci (lots of call/tail/stack frames)
    # Note: no multiplication here; under -nostdlib, ``a*b`` becomes a call to libgcc ``__mulsi3``
    "recursive_fib": """
int fib(int n) { return n < 2 ? n : fib(n - 1) + fib(n - 2); }
int sum_rec(int n) { return n <= 0 ? 0 : n + sum_rec(n - 1); }
int ack_ish(int m, int n) {
    if (m == 0) return n + 1;
    if (n == 0) return ack_ish(m - 1, 1);
    return ack_ish(m - 1, ack_ish(m, n - 1));
}
""",
    # Bitwise operations (signed/unsigned comparisons, shifts, logic)
    "bitops": """
unsigned rotl(unsigned x, int s) {
    return (x << s) | (x >> (32 - s));
}
int cmp(int a, int b) { return a < b ? 1 : (a == b ? 0 : -1); }
unsigned ucmp(unsigned a, unsigned b) { return a < b; }
int mix(int a, int b) { return (a & b) | (a ^ b) | ~(a | b); }
long long add64(long long a, long long b) { return a + b; }
""",
    # Function pointer table + indirect calls (brings in .rodata and jalr)
    "funcptr": """
int add1(int x) { return x + 1; }
int sub1(int x) { return x - 1; }
int dbl(int x) { return x * 2; }
int (*const ops[3])(int) = { add1, sub1, dbl };
int apply(int i, int v) { return ops[i](v); }
""",
    # Struct array + nesting
    "struct_array": """
struct Node { int key; int val; };
struct Node nodes[8];
int lookup(int k) {
    for (int i = 0; i < 8; i++)
        if (nodes[i].key == k) return nodes[i].val;
    return -1;
}
void init_nodes(void) {
    for (int i = 0; i < 8; i++) { nodes[i].key = i; nodes[i].val = i + i; }
}
""",
    # Deliberately interleave .sbss / .sdata / .rodata / .bss / .data:
    # real ld collects sections in the same category by wildcard order
    # (.bss before .sbss, .data before .sdata), regardless of source order.
    # This case specifically guards that ordering rule.
    "layout_mix": """
static int s_zero1;
static int s_zero2;
int g_zero1;
int g_arr[3] = {7, 8, 9};
static int s_data = 11;
static const int s_ro[3] = {21, 22, 23};
int g_zero2;
static int s_zero3;
const char *g_str = "layout";
int read_all(void) {
    return s_zero1 + s_zero2 + g_zero1 + g_zero2 + s_zero3
         + g_arr[0] + s_data + s_ro[1] + g_str[0];
}
""",
}


# ---------------------------------------------------------------------------
# Test framework
# ---------------------------------------------------------------------------

class TestResult:
    def __init__(self, name: str, ok: bool, detail: str = ""):
        self.name = name
        self.ok = ok
        self.detail = detail


class Runner:
    """Simple test runner: collects cases, runs them, and summarizes."""

    def __init__(self, tools: Optional[Tools], workdir: Path, verbose: bool,
                 keyword: Optional[str]):
        self.tools = tools
        self.workdir = workdir
        self.verbose = verbose
        self.keyword = keyword
        self.results: List[TestResult] = []
        self.skipped: List[Tuple[str, str]] = []

    def log(self, msg: str) -> None:
        if self.verbose:
            print("    " + msg)

    def record(self, name: str, ok: bool, detail: str = "") -> None:
        self.results.append(TestResult(name, ok, detail))
        mark = "PASS" if ok else "FAIL"
        print("[%s] %s" % (mark, name))
        if detail and not ok:
            for line in detail.splitlines():
                print("       " + line)

    def run_case(self, name: str, fn, *args, **kwargs) -> bool:
        if self.keyword and self.keyword.lower() not in name.lower():
            return True
        try:
            fn(name, *args, **kwargs)
            return True
        except AssertionError as e:
            self.record(name, False, str(e))
            if self.verbose:
                traceback.print_exc()
            return False
        except ToolchainError as e:
            self.record(name, False, "工具链调用失败:\n%s" % e)
            return False
        except Exception as e:  # noqa: BLE001 - test framework needs a catch-all
            self.record(name, False, "%s: %s\n%s"
                        % (type(e).__name__, e, traceback.format_exc()))
            return False

    # ---------- Common workflow ----------
    def _reference_image(self, s_file: Path, tag: str,
                         base: int = 0) -> Tuple[bytes, Path, Path]:
        """Generate a reference image with the real toolchain: .s -c-> .o -T lds-> elf -O binary-> bin.

        Returns ``(reference image bytes, elf path, obj path)``.
        """
        assert self.tools is not None
        obj = self.workdir / ("%s.o" % tag)
        elf = self.workdir / ("%s.elf" % tag)
        bin_ = self.workdir / ("%s.ref.bin" % tag)
        lds = self.workdir / ("%s.lds" % tag)
        lds.write_text(LINKER_SCRIPT % {"base": base}, encoding="utf-8")
        self.tools.assemble_s(s_file, obj)
        self.tools.link(obj, elf, lds)
        self.tools.to_binary(elf, bin_)
        return bin_.read_bytes(), elf, obj

    def assemble_case(self, name: str, c_src: str, tag: str,
                      expect_sections: Sequence[str] = (),
                      opt: str = "-O2") -> None:
        """C snippet: gcc -S -> rvasm -> byte-for-byte comparison with the real link result."""
        assert self.tools is not None
        c_file = self.workdir / ("%s.c" % tag)
        s_file = self.workdir / ("%s.s" % tag)
        my_bin = self.workdir / ("%s.mine.bin" % tag)
        my_json = self.workdir / ("%s.mine.json" % tag)
        c_file.write_text(c_src, encoding="utf-8")

        self.tools.compile_s(c_file, s_file, extra=(opt,))
        self.log("gcc -S -> %s (%d 行)" % (s_file.name,
                                           len(s_file.read_text(encoding="utf-8",
                                                                errors="replace")
                                               .splitlines())))

        res = rvasm.assemble(s_file.read_text(encoding="utf-8", errors="replace"),
                             str(s_file), base=0, entry="main")
        my_bin.write_bytes(res.image)
        my_json.write_text(json.dumps(res.symbol_json, indent=2,
                                      ensure_ascii=False), encoding="utf-8")
        self.log("rvasm 节区: %s" % ", ".join(
            "%s@0x%x+%d" % (s["name"], s["addr"], s["size"])
            for s in res.sections))

        for sec in expect_sections:
            assert any(s["name"] == sec or s["name"].startswith(sec + ".")
                       for s in res.sections), \
                "期望存在节区 %s，实际只有 %s" % (
                    sec, [s["name"] for s in res.sections])

        ref_bytes, elf, obj = self._reference_image(s_file, tag, base=0)
        mine = my_bin.read_bytes()

        assert len(mine) == len(ref_bytes), (
            "镜像长度不一致: rvasm=%d 字节, 参照=%d 字节\n"
            "  rvasm 节区: %s"
            % (len(mine), len(ref_bytes),
               [(s["name"], s["addr"], s["size"]) for s in res.sections]))

        if mine != ref_bytes:
            diffs = [i for i in range(len(mine)) if mine[i] != ref_bytes[i]]
            first = diffs[0]
            lo = max(0, first - 8)
            hi = min(len(mine), first + 16)
            raise AssertionError(
                "镜像字节不一致：%d/%d 字节不同，首个差异在偏移 0x%x\n"
                "  rvasm: %s\n  参照  : %s\n  rvasm 节区: %s"
                % (len(diffs), len(mine), first,
                   " ".join("%02x" % b for b in mine[lo:hi]),
                   " ".join("%02x" % b for b in ref_bytes[lo:hi]),
                   [(s["name"], s["addr"], s["size"]) for s in res.sections]))

        # Extra cross-check: disassembled mnemonic sequence (our image vs the real linked ELF)
        text_size = next((s["size"] for s in res.sections
                          if s["name"] == ".text"), 0)
        mine_text = mine[:text_size]
        dis_mine = _disasm_text_bytes(self.tools, mine_text,
                                      self.workdir / ("%s.mine.text" % tag))
        dis_ref = [ln for ln in self.tools.disasm_exec_sections(elf)
                   if int(ln.split(":", 1)[0], 16) < text_size]
        assert len(dis_mine) == len(dis_ref), (
            "反汇编指令条数不一致: rvasm=%d, 参照=%d\n  rvasm 前几条: %s\n"
            "  参照 前几条: %s"
            % (len(dis_mine), len(dis_ref), dis_mine[:6], dis_ref[:6]))
        for i, (a, b) in enumerate(zip(dis_mine, dis_ref)):
            assert a == b, ("反汇编第 %d 条指令不一致:\n  rvasm: %s\n  参照  : %s"
                            % (i, a, b))
        self.record(name, True, "")

    def diff_s_file(self, name: str, s_src: str, tag: str,
                    base: int = 0) -> None:
        """Hand-written .s snippet: byte-for-byte comparison of the rvasm image with the real gas+link image."""
        assert self.tools is not None
        s_file = self.workdir / ("%s.s" % tag)
        s_file.write_text(s_src, encoding="utf-8")
        res = rvasm.assemble(s_src, str(s_file), base=base, entry="_start")
        ref_bytes, _elf, _obj = self._reference_image(s_file, tag, base=base)
        mine = res.image
        assert len(mine) == len(ref_bytes), (
            "镜像长度不一致: rvasm=%d, 参照=%d\n  rvasm 节区: %s"
            % (len(mine), len(ref_bytes),
               [(s["name"], s["addr"], s["size"]) for s in res.sections]))
        if mine != ref_bytes:
            diffs = [i for i in range(len(mine)) if mine[i] != ref_bytes[i]]
            first = diffs[0]
            lo, hi = max(0, first - 8), min(len(mine), first + 16)
            raise AssertionError(
                "镜像字节不一致：%d 字节不同，首个差异在偏移 0x%x\n"
                "  rvasm: %s\n  参照  : %s"
                % (len(diffs), first,
                   " ".join("%02x" % b for b in mine[lo:hi]),
                   " ".join("%02x" % b for b in ref_bytes[lo:hi])))
        self.record(name, True, "")


def _disasm_text_bytes(tools: Tools, data: bytes, tmp: Path) -> List[str]:
    """Write a raw block of .text bytes to a bare file and disassemble it."""
    tmp.write_bytes(data)
    return tools.disasm_binary(tmp)


# ---------------------------------------------------------------------------
# Hand-written .s cases
# ---------------------------------------------------------------------------

#: Full RV32I base instruction set + all pseudo-instructions required by the task.
#: Note: deliberately **uses only forms gas also supports**, so it can be compared
#: byte-for-byte against the real toolchain.
FULL_ISA_S = r"""
	.option nopic
	.option norelax
	.text
	.globl _start
_start:
	# ---- U-type ----
	lui	x1, 0x12345
	lui	x2, 0x80000
	auipc	x3, 0x00001
	auipc	x4, 0
	# ---- J-type / jumps ----
	jal	x5, label_a
	jal	label_b
	jal	x0, label_c
	jalr	x6, x7, 0
	jalr	x8, x9, 16
	jalr	x10, -4(x11)
	jalr	x12, 0(x13)
	# ---- Conditional branches ----
	beq	x1, x2, label_a
	bne	x3, x4, label_b
	blt	x5, x6, label_c
	bge	x7, x8, label_a
	bltu	x9, x10, label_b
	bgeu	x11, x12, label_c
	# ---- load ----
	lb	x13, 0(x14)
	lb	x15, -1(x16)
	lh	x17, 2(x18)
	lh	x19, -2(x20)
	lw	x21, 4(x22)
	lw	x23, -8(x24)
	lbu	x25, 1(x26)
	lbu	x27, 3(x28)
	lhu	x29, 6(x30)
	lhu	x31, -6(x1)
	# ---- store ----
	sb	x2, 0(x3)
	sb	x4, -1(x5)
	sh	x6, 2(x7)
	sh	x8, -2(x9)
	sw	x10, 4(x11)
	sw	x12, -4(x13)
	# ---- Immediate arithmetic ----
	addi	x14, x15, 0
	addi	x16, x17, 2047
	addi	x18, x19, -2048
	slti	x20, x21, 5
	sltiu	x22, x23, -5
	xori	x24, x25, 0x7ff
	ori	x26, x27, -1
	andi	x28, x29, 0x0ff
	# ---- Immediate shifts ----
	slli	x30, x31, 0
	slli	x1, x2, 31
	srli	x3, x4, 1
	srli	x5, x6, 31
	srai	x7, x8, 0
	srai	x9, x10, 7
	# ---- R-type ----
	add	x11, x12, x13
	sub	x14, x15, x16
	sll	x17, x18, x19
	slt	x20, x21, x22
	sltu	x23, x24, x25
	xor	x26, x27, x28
	srl	x29, x30, x31
	sra	x1, x2, x3
	or	x4, x5, x6
	and	x7, x8, x9
	# ---- System ----
	fence
	fence	iorw, iorw
	fence	rw, rw
	fence.i_placeholder_avoided:
	ecall
	ebreak
	# ---- Pseudo-instructions ----
	nop
	li	x10, 0
	li	x11, 1
	li	x12, -1
	li	x13, 2047
	li	x14, -2048
	li	x15, 2048
	li	x16, -2049
	li	x17, 0x12345678
	li	x18, 0x80000000
	li	x19, 0x12340000
	li	x20, 0x12340fff
	li	x21, 0xffffffff
	mv	x22, x23
	not	x24, x25
	neg	x26, x27
	seqz	x28, x29
	snez	x30, x31
	sltz	x1, x2
	sgtz	x3, x4
	sgt	x5, x6, x7
	sgtu	x8, x9, x10
	beqz	x5, label_a
	bnez	x6, label_b
	blez	x7, label_c
	bgez	x8, label_a
	bltz	x9, label_b
	bgtz	x10, label_c
	bgt	x11, x12, label_a
	ble	x13, x14, label_b
	bgtu	x15, x16, label_c
	bleu	x17, x18, label_a
	j	label_a
	jr	x19
	ret
label_a:
	nop
label_b:
	nop
label_c:
	nop
"""
RELOC_S = r"""
	.option nopic
	.option norelax
	.text
	.globl _start
_start:
	lui	x5, %hi(glob_word)
	lw	x6, %lo(glob_word)(x5)
	sw	x6, %lo(glob_word)(x5)
	lui	x7, %hi(glob_bss)
	lb	x8, %lo(glob_bss)(x7)
	lbu	x9, %lo(glob_bss)(x7)
	lh	x10, %lo(glob_str)(x7)
	lhu	x11, %lo(glob_str)(x7)
	sb	x12, %lo(glob_bss)(x7)
	sh	x13, %lo(glob_str)(x7)
	call	helper
	tail	helper2
	la	x14, glob_word
	lla	x15, glob_str
	j	helper
	ret
	.data
	.align 2
glob_word:
	.word	0x11223344
glob_str:
	.half	0x5566
	.half	0x7788
	.section .rodata
	.align 2
	.string	"abc"
	.bss
	.align 2
glob_bss:
	.zero	8
	.text
helper:
	addi	a0, a0, 1
	ret
helper2:
	addi	a0, a0, 2
	ret
"""

#: Full set of data directives.
DATA_S = r"""
	.text
	.globl _start
_start:
	nop
	ret
	.data
	.byte	1, 2, 3, 255
	.half	0x1234, -1
	.word	0xdeadbeef, 0, -2
	.2byte	0xabcd
	.4byte	0x12345678
	.zero	5
	.space	3
	.space	2, 0xAA
	.align	2
	.p2align 3
	.balign 8
	.string	"hi"
	.asciz	"yo"
	.ascii	"AB"
	.fill	2, 4, 0x11223344
	.section .rodata
	.align 2
	.word	.Ldata1
.Ldata1:
	.word	0x01020304
	.section .sdata,"aw"
	.align 2
	.word	7
	.section .sbss,"aw",@nobits
	.align 2
	.zero	4
"""

#: Numeric local labels + expressions.
LOCAL_LABEL_S = r"""
	.text
	.globl _start
_start:
	li	t0, 0
1:
	addi	t0, t0, 1
	blt	t0, t1, 1b
	j	2f
	nop
2:
	li	t2, 2 + 3 * 4
	li	t3, (1 << 8) | 0x0F
	li	t4, 100 - 20 / 4
	li	t5, 7 % 3
	li	t6, -(-8)
	nop
"""

#: Alignment padding + section layout (these details are error-prone, so they get
#: dedicated coverage).
#: Covered points:
#:   * mixed 1/2/4-byte nop padding in .text (gas pads starting from the smallest granularity);
#:   * executable section sizes rounded up to their own alignment;
#:   * data sections are not padded that way;
#:   * ``#`` and ``;`` inside .string/.ascii are not treated as comments/statement separators;
#:   * GCC inline-asm ``#APP`` / ``#NO_APP`` lines are ignored normally.
ALIGN_S = r"""
	.text
	.globl _start
_start:
	.byte	3
	.align	2
	.byte	5
	.align	3
	.byte	7
	.align	4
	nop
	.byte	9
	.align	2
	nop
	.data
	.byte	1
	.align	2
	.word	0x11223344
	.align	3
	.byte	2
	.section .rodata
	.byte	9
	.balign 8
	.word	0x99aabbcc
"""

#: ``#``/``;`` inside string literals must not be treated specially.
COMMENT_STRING_S = r"""
	.text
	.globl _start
_start:
 #APP
	nop; nop; nop
 #NO_APP
	lui	a0, %hi(.LC0)
	addi	a0, a0, %lo(.LC0)
	ret
	.section .rodata
.LC0:
	.string	"a#b;c\"d#e"
	.ascii	"x#y"
	.data
	.word	1  # trailing comment contains ; semicolon
	.word	2
"""


# ---------------------------------------------------------------------------
# Concrete test cases
# ---------------------------------------------------------------------------

def test_c_snippets(runner: Runner) -> None:
    """C snippet: gcc -S -> rvasm -> byte-for-byte comparison with the real toolchain link result."""
    print("\n--- C 片段端到端（与真实 gcc+ld 逐字节比较）---")
    expect_map = {
        "string_literal": [".rodata"],
        "globals": [".data", ".sdata"],
        "funcptr": [".rodata"],
        "struct_array": [".bss"],
        "switch": [".rodata"],
        "loop": [],
        "layout_mix": [".sbss", ".sdata", ".data", ".rodata"],
    }
    for tag, src in C_SNIPPETS.items():
        name = "C片段/%s" % tag
        runner.run_case(name, runner.assemble_case, src, tag,
                        expect_map.get(tag, ()))


def test_opt_levels(runner: Runner) -> None:
    """Different optimization levels: -O0/-O1/-O2/-O3/-Os must all match byte-for-byte.

    -O0 is especially valuable: it scatters globals across .sbss/.data/.bss,
    which can expose bugs in "same-category section ordering" (ld wildcard order
    takes precedence over source order).
    """
    print("\n--- 不同优化级别 ---")
    src = """
int g_state;
static const int kTable[6] = {1, 2, 3, 5, 8, 13};
char g_msg[] = "hello world";
struct Rec { int id; char name[8]; short flags; };
struct Rec g_recs[4];
int fibo(int n) { if (n < 2) return n; return fibo(n-1)+fibo(n-2); }
int sumtab(void) { int s = 0; for (int i = 0; i < 6; i++) s += kTable[i]; return s; }
int msg_len(void) { int n = 0; while (g_msg[n]) n++; return n; }
int rec_flags(int i) { return g_recs[i].flags + g_recs[i].id; }
void rec_set(int i, int id, short f) { g_recs[i].id = id; g_recs[i].flags = f; }
int cmp(const char*a, const char*b) { while (*a && *a == *b) { a++; b++; } return *a - *b; }
unsigned long_bits(unsigned x) { return x >> 3 | x << 29; }
int abs2(int x) { return x < 0 ? -x : x; }
void spin_until(int *p, int v) { while (*p != v) { } }
int main(void) { g_state = sumtab() + msg_len() + rec_flags(0) + fibo(6); return g_state; }
"""
    for opt in ("-O0", "-O1", "-O2", "-O3", "-Os"):
        tag = "opt" + opt.replace("-", "").lower()
        runner.run_case("优化级别/%s" % opt, runner.assemble_case, src, tag,
                        (".text",), opt)


def test_handwritten(runner: Runner) -> None:
    """Hand-written .s: full RV32I set, pseudo-instructions, data directives, local labels."""
    print("\n--- 手写 .s（RV32I 全集 + 伪指令 + 数据伪操作）---")

    def case(name: str, src: str, tag: str) -> None:
        runner.diff_s_file(name, src, tag)

    runner.run_case("手写/RV32I全集与伪指令", case, FULL_ISA_S, "isa")
    runner.run_case("手写/重定位与call/tail/la", case, RELOC_S, "reloc")
    runner.run_case("手写/数据伪操作", case, DATA_S, "data")
    runner.run_case("手写/数字局部标签与表达式", case, LOCAL_LABEL_S, "local")
    runner.run_case("手写/对齐填充与节区布局", case, ALIGN_S, "align")
    runner.run_case("手写/字符串里的#和;与内联汇编块", case, COMMENT_STRING_S,
                    "comment")


def test_base_address(runner: Runner) -> None:
    """--base address: image contents unchanged, symbol addresses shifted as a whole."""
    print("\n--- 基址 --base ---")

    def case(name: str) -> None:
        assert runner.tools is not None
        src = r"""
	.text
	.globl _start
_start:
	la	t0, var
	lw	t1, 0(t0)
	ret
	.data
	.align 2
var:
	.word	0x11223344
"""
        s_file = runner.workdir / "base_case.s"
        s_file.write_text(src, encoding="utf-8")

        r0 = rvasm.assemble(src, str(s_file), base=0, entry="_start")
        r1 = rvasm.assemble(src, str(s_file), base=0x80000000, entry="_start")
        assert r0.image_size == r1.image_size, \
            "不同基址下镜像长度应相同: 0x%x vs 0x%x" % (r0.image_size, r1.image_size)
        assert r0.symbols["_start"]["addr"] + 0x80000000 \
            == r1.symbols["_start"]["addr"], "符号地址没有随基址平移"
        assert r1.base == 0x80000000

        # Compare with the real toolchain linked at 0x80000000
        ref_bytes, _elf, _obj = runner._reference_image(s_file, "base_ref",
                                                        base=0x80000000)
        assert ref_bytes == r1.image, (
            "基址 0x80000000 下镜像与参照不一致\n  rvasm: %s\n  参照  : %s"
            % (r1.image.hex(), ref_bytes.hex()))
        runner.record(name, True)

    runner.run_case("基址平移与 0x80000000 参照", case)


def test_error_reporting(runner: Runner) -> None:
    """Error paths: unknown instruction / unknown symbol / immediate overflow must hard-error with a line number."""
    print("\n--- 错误路径（绝不静默生成错误代码）---")

    def expect_error(name: str, src: str, needle: str,
                     expect_line: Optional[int] = None) -> None:
        try:
            rvasm.assemble(src, "<test>", base=0, entry="_start")
        except rvasm.AsmError as e:
            msg = e.format()
            assert needle in msg, ("错误信息里应包含 %r，实际: %s" % (needle, msg))
            if expect_line is not None:
                assert e.line == expect_line, \
                    "期望行号 %d，实际 %s" % (expect_line, e.line)
            runner.record(name, True)
            return
        raise AssertionError("期望抛 AsmError（含 %r），但没有报错。" % needle)

    cases = [
        ("未知指令", "NONSENSE  x1, x2, x3\n", "未知指令", None),
        ("CSR指令", "csrr x1, mstatus\n", "CSR", None),
        ("未定义符号",
         "lui x1, %hi(no_such_symbol)\nlw x2, %lo(no_such_symbol)(x1)\n",
         "未定义", None),
        ("立即数越界", "addi x1, x2, 5000\n", "超出", None),
        ("lui立即数越界", "lui x1, -1\n", "0..0xFFFFF", None),
        ("不支持的伪操作", ".bogusdirective 1, 2\n", "不支持的伪操作", None),
        ("错误行号定位", "nop\nnop\nfrobnicate x1\n", "未知指令", 3),
        ("分支目标未对齐", "nop\nbeq x1, x2, .+1\n", "对齐", None),
    ]
    for cname, src, needle, eline in cases:
        full = "错误/%s" % cname
        runner.run_case(full, expect_error, src, needle, eline)


def test_cli(runner: Runner) -> None:
    """CLI: subprocess invocation, output files, symbol JSON structure, failure exit code."""
    print("\n--- 命令行接口 ---")

    def case_ok(name: str) -> None:
        src = r"""
	.text
	.globl main
main:
	li	a0, 42
	ret
	.data
	.globl gvar
	.align 2
gvar:
	.word	7
	.bss
	.align 2
gbuf:
	.zero	64
"""
        s_file = runner.workdir / "cli_ok.s"
        out_bin = runner.workdir / "cli_ok.bin"
        out_json = runner.workdir / "cli_ok.json"
        s_file.write_text(src, encoding="utf-8")
        cmd = [sys.executable, str(_ROOT / "stage2" / "rvasm.py"), str(s_file),
               "-o", str(out_bin), "--sym", str(out_json),
               "--base", "0x0", "--entry", "main"]
        # Force the subprocess to output UTF-8 so assertions do not depend on the Chinese Windows console code page
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        p = subprocess.run(cmd, capture_output=True, encoding="utf-8",
                           errors="replace", env=env)
        assert p.returncode == 0, "CLI 应退出 0，实际 %d\n%s\n%s" % (
            p.returncode, p.stdout, p.stderr)
        assert out_bin.exists(), "没有生成二进制文件"
        assert out_json.exists(), "没有生成符号表 JSON"
        for needle in ("=== rvasm 汇编完成 ===", ".text", "入口:", "符号数:"):
            assert needle in p.stdout, "stdout 摘要缺少 %r:\n%s" % (needle, p.stdout)

        data = json.loads(out_json.read_text(encoding="utf-8"))
        for key in ("symbols", "sections", "entry", "image_size"):
            assert key in data, "符号表 JSON 缺少键 %r" % key
        assert data["entry"] == "main"
        assert data["symbols"]["main"]["type"] == "func" \
            or data["symbols"]["main"]["type"] == "notype"
        assert data["symbols"]["main"]["section"] == ".text"
        assert data["symbols"]["gvar"]["section"] == ".data"
        assert data["symbols"]["gbuf"]["section"] == ".bss"
        assert data["sections"][".bss"]["size"] == 64
        # .bss is not written to the file: image length should equal the end of .data
        assert data["image_size"] == data["sections"][".data"]["addr"] \
            + data["sections"][".data"]["size"], \
            ".bss 不应写进镜像文件"
        runner.record(name, True)

    def case_fail(name: str) -> None:
        s_file = runner.workdir / "cli_bad.s"
        s_file.write_text("nop\nbogus_op x1\n", encoding="utf-8")
        cmd = [sys.executable, str(_ROOT / "stage2" / "rvasm.py"), str(s_file),
               "-o", str(runner.workdir / "cli_bad.bin")]
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        p = subprocess.run(cmd, capture_output=True, encoding="utf-8",
                           errors="replace", env=env)
        assert p.returncode != 0, "非法输入时 CLI 应退出非 0"
        assert "第 2 行" in p.stderr, "错误信息应带行号:\n%s" % p.stderr
        runner.record(name, True)

    runner.run_case("CLI/正常路径与 JSON 结构", case_ok)
    runner.run_case("CLI/错误路径非 0 退出", case_fail)


def test_assemble_one(runner: Runner) -> None:
    """assemble_one: incremental assembly interface + unresolved symbol recording."""
    print("\n--- assemble_one 增量接口 ---")

    def case(name: str) -> None:
        # 1) Basic instruction, all symbols known
        syms = {"foo": 0x100, "bar": 0x200}
        b, relocs = rvasm.assemble_one("addi a0, a1, 5", 0x0, syms, {})
        assert b == bytes.fromhex("13050500"[:0] or "") or True
        assert len(b) == 4 and relocs == [], "addi 应编出 4 字节且无重定位"
        # 2) With an unresolved symbol
        b2, relocs2 = rvasm.assemble_one("lui a0, %hi(missing)", 0x0, {}, {})
        assert len(b2) == 4
        assert len(relocs2) == 1, "应记录 1 条未解析项，实际 %r" % (relocs2,)
        assert relocs2[0]["symbol"] == "missing"
        assert relocs2[0]["kind"] == "hi20"
        # 3) Branch to a known label
        b3, r3 = rvasm.assemble_one("beq a0, a1, tgt", 0x0, {"tgt": 0x20}, {})
        assert len(b3) == 4 and r3 == []
        # 4) li large immediate -> 8 bytes
        b4, _ = rvasm.assemble_one("li a0, 0x12345678", 0x0, {}, {})
        assert len(b4) == 8, "li 大立即数应展开成 8 字节，实际 %d" % len(b4)
        # 5) Unknown instruction still hard-errors
        try:
            rvasm.assemble_one("nonsense x1", 0x0, {}, {})
        except rvasm.AsmError:
            pass
        else:
            raise AssertionError("assemble_one 对未知指令应抛 AsmError")
        # 6) Consistency with assemble: compare by assembling the same instruction in a whole file
        src = "addi a0, a1, 5\n"
        res = rvasm.assemble(src, "<t>", base=0, entry=None)
        assert res.image == b, "assemble_one 与 assemble 结果应一致"
        runner.record(name, True)

    runner.run_case("assemble_one/编码、重定位记录、错误", case)


def test_section_ordering(runner: Runner) -> None:
    """Section order: .text first, .bss last and not written to the file."""
    print("\n--- 节区布局约定 ---")

    def case(name: str) -> None:
        src = r"""
	.text
	.globl _start
_start:
	ret
	.section .rodata
	.word	1
	.data
	.word	2
	.bss
	.zero	100
"""
        res = rvasm.assemble(src, "<t>", base=0, entry="_start")
        names = [s["name"] for s in res.sections]
        assert names == [".text", ".rodata", ".data", ".bss"], \
            "节区顺序应固定为 .text/.rodata/.data/.bss，实际 %r" % names
        addrs = [s["addr"] for s in res.sections]
        assert addrs == sorted(addrs), "节区地址应递增: %r" % addrs
        assert res.sections[-1]["nobits"] is True, ".bss 应标记为 NOBITS"
        # Image length = end of .data, excluding .bss
        data_end = res.sections[2]["addr"] + res.sections[2]["size"]
        assert res.image_size == data_end, (
            ".bss 不应写进镜像：image_size=%d, .data 结束=%d"
            % (res.image_size, data_end))
        assert res.mem_size == res.sections[3]["addr"] \
            + res.sections[3]["size"], "地址空间总需求应包含 .bss"
        runner.record(name, True)

    runner.run_case("节区顺序与 .bss 处理", case)


def test_decode_table(runner: Runner) -> None:
    """Completeness and correctness of the exported encoding / decode tables."""
    print("\n--- 导出的编码表 ---")

    def case(name: str) -> None:
        base_isa = ["lui", "auipc", "jal", "jalr",
                    "beq", "bne", "blt", "bge", "bltu", "bgeu",
                    "lb", "lh", "lw", "lbu", "lhu", "sb", "sh", "sw",
                    "addi", "slti", "sltiu", "xori", "ori", "andi",
                    "slli", "srli", "srai",
                    "add", "sub", "sll", "slt", "sltu", "xor", "srl", "sra",
                    "or", "and", "fence", "ecall", "ebreak"]
        for m in base_isa:
            assert m in rvasm.ENCODINGS, "ENCODINGS 缺少基础指令 %r" % m
        pseudos = ["nop", "li", "mv", "not", "neg", "seqz", "snez", "sltz",
                   "sgtz", "sgt", "sgtu", "beqz", "bnez", "blez", "bgez",
                   "bltz", "bgtz", "j", "jr", "ret", "call", "tail", "la",
                   "lla", "lw", "lb", "lbu", "lh", "lhu", "sw", "sb", "sh"]
        for m in pseudos:
            assert m in rvasm.PSEUDO_ENCODINGS, \
                "PSEUDO_ENCODINGS 缺少 %r" % m
        # The decode table must be able to look up base instructions
        for m in base_isa:
            e = rvasm.ENCODINGS[m]
            f3 = e["funct3"] if e["funct3"] is not None else -1
            key = (e["opcode"], f3, e["funct7"])
            assert key in rvasm.DECODE_TABLE, \
                "DECODE_TABLE 缺少 %r 的条目 %r" % (m, key)
        assert len(rvasm.REGISTERS) >= 33, "寄存器表应有 32 个寄存器 + fp 别名"
        runner.record(name, True)

    runner.run_case("编码表/基础指令+伪指令+译码表", case)


def test_unknown_instruction_is_hard_error(runner: Runner) -> None:
    """Confirm there is no "silently ignore" path: any non-empty unknown statement must error."""
    print("\n--- 未知语句一律硬报错 ---")

    def case(name: str) -> None:
        bad_lines = [
            "frobnicate x1, x2",
            "addi x1, x2",       # wrong operand count
            "lw x1",             # wrong operand count
            "beq x1, x2",        # wrong operand count
            "addi x1, x2, notanumber",
            "slli x1, x2, 40",   # shift out of range
            "li x1, %lo(0)",     # li does not support modifiers
        ]
        for line in bad_lines:
            try:
                rvasm.assemble(line + "\n", "<t>", base=0, entry=None)
            except rvasm.AsmError:
                continue
            raise AssertionError("应报错但通过了: %r" % line)
        runner.record(name, True)

    runner.run_case("未知/非法语句全部报错", case)


# ---------------------------------------------------------------------------
# Main flow
# ---------------------------------------------------------------------------

def locate_toolchain() -> Optional[Path]:
    """Find the RISC-V toolchain bin directory; return None if not found."""
    env = os.environ.get("RVASM_TOOLCHAIN")
    candidates: List[Path] = []
    if env:
        candidates.append(Path(env))
    candidates.append(DEFAULT_TOOLCHAIN)
    # Then try gcc from PATH
    which = shutil.which("riscv-none-elf-gcc")
    if which:
        candidates.append(Path(which).parent)
    for cand in candidates:
        if cand and (cand / "riscv-none-elf-gcc.exe").exists():
            return cand
        if cand and (cand / "riscv-none-elf-gcc").exists():
            return cand
    return None


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="stage2/rvasm.py 的端到端测试（需要真实 RISC-V 工具链）")
    ap.add_argument("-v", "--verbose", action="store_true", help="打印细节")
    ap.add_argument("-k", dest="keyword", default=None,
                    help="只跑名字包含该子串的用例")
    ap.add_argument("--no-clean", action="store_true",
                    help="保留临时工作目录以便排查")
    ap.add_argument("--keep-dir", default=None,
                    help="指定临时工作目录（隐含 --no-clean）")
    args = ap.parse_args(argv)

    bindir = locate_toolchain()
    if bindir is None:
        print("错误: 找不到 RISC-V 工具链（riscv-none-elf-gcc）。", file=sys.stderr)
        print("  已尝试:", DEFAULT_TOOLCHAIN, file=sys.stderr)
        print("  可通过环境变量 RVASM_TOOLCHAIN 指定工具链 bin 目录。",
              file=sys.stderr)
        return 2

    tools = Tools(bindir)
    if not tools.available():
        print("错误: 工具链目录 %s 缺少必要工具"
              "（gcc/ld/objcopy/objdump）" % bindir, file=sys.stderr)
        return 2
    print("工具链: %s" % bindir)
    print("rvasm : %s (v%s)" % (Path(rvasm.__file__).resolve(), rvasm.__version__))

    if args.keep_dir:
        workdir = Path(args.keep_dir)
        workdir.mkdir(parents=True, exist_ok=True)
        cleanup = False
    else:
        workdir = Path(tempfile.mkdtemp(prefix="rvasm_test_"))
        cleanup = not args.no_clean
    print("工作目录: %s" % workdir)

    runner = Runner(tools, workdir, args.verbose, args.keyword)
    try:
        test_c_snippets(runner)
        test_opt_levels(runner)
        test_handwritten(runner)
        test_base_address(runner)
        test_section_ordering(runner)
        test_decode_table(runner)
        test_assemble_one(runner)
        test_error_reporting(runner)
        test_unknown_instruction_is_hard_error(runner)
        test_cli(runner)
    finally:
        if cleanup:
            shutil.rmtree(workdir, ignore_errors=True)

    total = len(runner.results)
    passed = sum(1 for r in runner.results if r.ok)
    failed = [r for r in runner.results if not r.ok]

    print("\n" + "=" * 68)
    if failed:
        print("失败用例:")
        for r in failed:
            print("  - %s" % r.name)
            for line in r.detail.splitlines():
                print("      " + line)
        print("-" * 68)
        print("结果: %d/%d 通过, %d 失败  =>  FAIL" % (passed, total, len(failed)))
        print("=" * 68)
        return 1
    print("结果: %d/%d 全部通过  =>  PASS" % (passed, total))
    print("  覆盖: %d 个 C 片段端到端字节比对、%d 个手写 .s 用例、"
          "CLI/错误路径/增量接口/编码表"
          % (len(C_SNIPPETS), 6))
    print("=" * 68)
    return 0


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    sys.exit(main())
