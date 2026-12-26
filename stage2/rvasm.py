#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RV32I assembler and linker (pure Python standard library, no third-party deps).

This project compiles C to Brainfuck and reuses real GCC as the front end:

    C source --(riscv-none-elf-gcc -march=rv32i -mabi=ilp32 -S)--> GNU as .s
    .s       --(stage2/rvasm.py)--> flat binary image + symbol table JSON
    image    --(stage2/rv32i_to_s1.py)--> RV32I execution body written in BF

This file assembles GCC-emitted ``.s`` into a flat memory image that can be
executed directly by address, and records the section layout and symbol
addresses in JSON for the code generator and debugger.

CLI::

    python stage2/rvasm.py input.s -o out.bin --sym out.json [--base 0x0] [--entry main]

The flat image has a default base of ``0x00000000`` (override with ``--base``)
and lays out sections in the fixed order ``.text*``, ``.rodata*``/``.srodata*``,
``.data*``/``.sdata*``, ``.bss*``/``.sbss*``.  ``.bss`` is not written to the
file (it only occupies address space), and the image is truncated at the end
of the last section with contents.  The symbol table JSON holds ``symbols``,
``sections``, ``entry``, ``image_size``, ``base``, ``mem_size`` and
``instructions`` (used by the code heatmap).

Input must be compiled with ``-mno-relax``: linker relaxation is out of scope.
Even with ``-mno-relax``, GCC emits explicit relocations (``lui rd,%hi(sym)`` /
``addi rd,rd,%lo(sym)``); ``%hi`` / ``%lo`` / ``%pcrel_hi`` / ``%pcrel_lo`` are
fully supported and unknown modifiers raise an error.

Design: parse once, iterate the layout to a fixed point because ``li`` and
expanded out-of-range branches change size, then emit.  There is no relocation
table because assembly and linking happen together.  Unknown instructions,
unknown symbols and out-of-range immediates raise :class:`AsmError` with a
line number rather than silently emitting wrong code.

Exports: ``ENCODINGS``, ``PSEUDO_ENCODINGS``, ``DECODE_TABLE``, ``assemble``,
``assemble_one``.  See stage2/README_rvasm.md for CLI, output format and design,
and DESIGN.md for the overall stage split.
"""

from __future__ import annotations

import argparse
import json
import re
import struct
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

__version__ = "1.0.0"

__all__ = [
    "AsmError",
    "AssembleResult",
    "assemble",
    "assemble_one",
    "ENCODINGS",
    "PSEUDO_ENCODINGS",
    "DECODE_TABLE",
    "REGISTERS",
    "reg_number",
    "__version__",
]

# ---------------------------------------------------------------------------
# 0. basic constants and register table
# ---------------------------------------------------------------------------

#: Register name -> number (ABI names and xN names).
REGISTERS: Dict[str, int] = {
    "zero": 0, "ra": 1, "sp": 2, "gp": 3, "tp": 4,
    "t0": 5, "t1": 6, "t2": 7,
    "s0": 8, "fp": 8, "s1": 9,
    "a0": 10, "a1": 11, "a2": 12, "a3": 13, "a4": 14, "a5": 15,
    "a6": 16, "a7": 17,
    "s2": 18, "s3": 19, "s4": 20, "s5": 21, "s6": 22,
    "s7": 23, "s8": 24, "s9": 25, "s10": 26, "s11": 27,
    "t3": 28, "t4": 29, "t5": 30, "t6": 31,
}
for _i in range(32):
    REGISTERS.setdefault("x%d" % _i, _i)

MASK32 = 0xFFFFFFFF
MASK12 = 0xFFF
MASK20 = 0xFFFFF


class AsmError(Exception):
    """Assembler error. ``line`` is the 1-based source line, or ``None``."""

    def __init__(self, line: Optional[int], msg: str):
        self.line = line
        self.msg = msg
        super().__init__(self.format())

    def format(self) -> str:
        if self.line is None:
            return "错误: %s" % self.msg
        return "错误(第 %d 行): %s" % (self.line, self.msg)


def reg_number(tok: str) -> int:
    """Convert a register name (``a0`` / ``x10``) to its number."""
    t = tok.strip().lower()
    if t in REGISTERS:
        return REGISTERS[t]
    raise AsmError(None, "无法识别的寄存器名: %r" % tok)


# ---------------------------------------------------------------------------
# 1. instruction encoding tables (also queried by simulators/disassemblers)
# ---------------------------------------------------------------------------

#: Base instruction encoding description. Fields:
#:
#:   ``fmt``    instruction format: ``R`` / ``I`` / ``IS`` (shift immediate) /
#:              ``S`` / ``B`` / ``U`` / ``J`` / ``FENCE`` / ``SYS``
#:   ``opcode`` 7-bit primary opcode
#:   ``funct3`` funct3 field (None when absent)
#:   ``funct7`` funct7 field (R type and shifts only)
ENCODINGS: Dict[str, Dict[str, Any]] = {}


def _enc(name: str, fmt: str, opcode: int, funct3: Optional[int] = None,
         funct7: Optional[int] = None) -> None:
    ENCODINGS[name] = {"fmt": fmt, "opcode": opcode,
                       "funct3": funct3, "funct7": funct7}


# --- U type ---
_enc("lui", "U", 0x37)
_enc("auipc", "U", 0x17)
# --- J type ---
_enc("jal", "J", 0x6F)
# --- I type ---
_enc("jalr", "I", 0x67, 0)
_enc("lb", "I", 0x03, 0)
_enc("lh", "I", 0x03, 1)
_enc("lw", "I", 0x03, 2)
_enc("lbu", "I", 0x03, 4)
_enc("lhu", "I", 0x03, 5)
_enc("addi", "I", 0x13, 0)
_enc("slti", "I", 0x13, 2)
_enc("sltiu", "I", 0x13, 3)
_enc("xori", "I", 0x13, 4)
_enc("ori", "I", 0x13, 6)
_enc("andi", "I", 0x13, 7)
# --- shift immediates (I type variant, funct7 selects srli/srai) ---
_enc("slli", "IS", 0x13, 1, 0x00)
_enc("srli", "IS", 0x13, 5, 0x00)
_enc("srai", "IS", 0x13, 5, 0x20)
# --- S type ---
_enc("sb", "S", 0x23, 0)
_enc("sh", "S", 0x23, 1)
_enc("sw", "S", 0x23, 2)
# --- B type ---
_enc("beq", "B", 0x63, 0)
_enc("bne", "B", 0x63, 1)
_enc("blt", "B", 0x63, 4)
_enc("bge", "B", 0x63, 5)
_enc("bltu", "B", 0x63, 6)
_enc("bgeu", "B", 0x63, 7)
# --- R type ---
_enc("add", "R", 0x33, 0, 0x00)
_enc("sub", "R", 0x33, 0, 0x20)
_enc("sll", "R", 0x33, 1, 0x00)
_enc("slt", "R", 0x33, 2, 0x00)
_enc("sltu", "R", 0x33, 3, 0x00)
_enc("xor", "R", 0x33, 4, 0x00)
_enc("srl", "R", 0x33, 5, 0x00)
_enc("sra", "R", 0x33, 5, 0x20)
_enc("or", "R", 0x33, 6, 0x00)
_enc("and", "R", 0x33, 7, 0x00)
# --- M extension (funct7 = 0x01) ---
# Emitted by `-march=rv32im`; stage2 supports all RV32M operations.
_enc("mul", "R", 0x33, 0, 0x01)
_enc("mulh", "R", 0x33, 1, 0x01)
_enc("mulhsu", "R", 0x33, 2, 0x01)
_enc("mulhu", "R", 0x33, 3, 0x01)
_enc("div", "R", 0x33, 4, 0x01)
_enc("divu", "R", 0x33, 5, 0x01)
_enc("rem", "R", 0x33, 6, 0x01)
_enc("remu", "R", 0x33, 7, 0x01)
# --- system ---
_enc("fence", "FENCE", 0x0F, 0)
_enc("ecall", "SYS", 0x73, 0)
_enc("ebreak", "SYS", 0x73, 0)

#: ``(opcode, funct3, funct7) -> mnemonic`` decode table; no funct3 uses -1.
DECODE_TABLE: Dict[Tuple[int, int, Optional[int]], str] = {}
for _name, _e in ENCODINGS.items():
    _f3 = _e["funct3"] if _e["funct3"] is not None else -1
    DECODE_TABLE.setdefault((_e["opcode"], _f3, _e["funct7"]), _name)

#: Pseudo-instruction expansion descriptions (for docs and external tools; the
#: encoder does the actual expansion).  A tuple ``size`` means variable length.
PSEUDO_ENCODINGS: Dict[str, Dict[str, Any]] = {
    "nop":   {"expand": ["addi x0, x0, 0"], "size": 4},
    "li":    {"expand": ["addi rd, x0, imm"],
              "expand_wide": ["lui rd, hi20", "addi rd, rd, lo12"],
              "size": (4, 8), "note": "超出 12 位有符号范围时展开成 2 条；lo12==0 时只发 lui"},
    "mv":    {"expand": ["addi rd, rs, 0"], "size": 4},
    "not":   {"expand": ["xori rd, rs, -1"], "size": 4},
    "neg":   {"expand": ["sub rd, x0, rs"], "size": 4},
    "seqz":  {"expand": ["sltiu rd, rs, 1"], "size": 4},
    "snez":  {"expand": ["sltu rd, x0, rs"], "size": 4},
    "sltz":  {"expand": ["slt rd, rs, x0"], "size": 4},
    "sgtz":  {"expand": ["slt rd, x0, rs"], "size": 4},
    "sgt":   {"expand": ["slt rd, rt, rs"], "size": 4},
    "sgtu":  {"expand": ["sltu rd, rt, rs"], "size": 4},
    "beqz":  {"expand": ["beq rs, x0, label"], "size": (4, 8),
              "note": "目标超出 ±4KiB 时自动展开成「反向分支 + jal」"},
    "bnez":  {"expand": ["bne rs, x0, label"], "size": (4, 8)},
    "blez":  {"expand": ["bge x0, rs, label"], "size": (4, 8)},
    "bgez":  {"expand": ["bge rs, x0, label"], "size": (4, 8)},
    "bltz":  {"expand": ["blt rs, x0, label"], "size": (4, 8)},
    "bgtz":  {"expand": ["blt x0, rs, label"], "size": (4, 8)},
    "bgt":   {"expand": ["blt rt, rs, label"], "size": (4, 8)},
    "ble":   {"expand": ["bge rt, rs, label"], "size": (4, 8)},
    "bgtu":  {"expand": ["bltu rt, rs, label"], "size": (4, 8)},
    "bleu":  {"expand": ["bgeu rt, rs, label"], "size": (4, 8)},
    "j":     {"expand": ["jal x0, label"], "size": 4},
    "jr":    {"expand": ["jalr x0, rs, 0"], "size": 4},
    "ret":   {"expand": ["jalr x0, ra, 0"], "size": 4},
    "call":  {"expand": ["auipc ra, %pcrel_hi(sym)", "jalr ra, ra, %pcrel_lo(sym)"],
              "size": 8, "note": "对应 gas 在 -mno-relax 下的 auipc+jalr 序列"},
    "tail":  {"expand": ["auipc t1, %pcrel_hi(sym)", "jalr x0, t1, %pcrel_lo(sym)"],
              "size": 8, "note": "会改写 t1(x6)"},
    "la":    {"expand": ["auipc rd, %pcrel_hi(sym)", "addi rd, rd, %pcrel_lo(sym)"],
              "size": 8},
    "lla":   {"expand": ["auipc rd, %pcrel_hi(sym)", "addi rd, rd, %pcrel_lo(sym)"],
              "size": 8},
    "lw":    {"expand_alt": ["auipc rd, %pcrel_hi(sym)", "lw rd, %pcrel_lo(sym)(rd)"],
              "size": (4, 8), "note": "`lw rd, symbol` 形式展开成 2 条"},
    "lb":    {"expand_alt": ["auipc rd, %pcrel_hi(sym)", "lb rd, %pcrel_lo(sym)(rd)"],
              "size": (4, 8)},
    "lbu":   {"expand_alt": ["auipc rd, %pcrel_hi(sym)", "lbu rd, %pcrel_lo(sym)(rd)"],
              "size": (4, 8)},
    "lh":    {"expand_alt": ["auipc rd, %pcrel_hi(sym)", "lh rd, %pcrel_lo(sym)(rd)"],
              "size": (4, 8)},
    "lhu":   {"expand_alt": ["auipc rd, %pcrel_hi(sym)", "lhu rd, %pcrel_lo(sym)(rd)"],
              "size": (4, 8)},
    "sw":    {"expand_alt": ["auipc t1, %pcrel_hi(sym)", "sw rs, %pcrel_lo(sym)(t1)"],
              "size": (4, 8), "note": "`sw rs, symbol` 形式借用 t1(x6) 作暂存寄存器"},
    "sb":    {"expand_alt": ["auipc t1, %pcrel_hi(sym)", "sb rs, %pcrel_lo(sym)(t1)"],
              "size": (4, 8), "note": "`sb rs, symbol` 形式借用 t1(x6) 作暂存寄存器"},
    "sh":    {"expand_alt": ["auipc t1, %pcrel_hi(sym)", "sh rs, %pcrel_lo(sym)(t1)"],
              "size": (4, 8), "note": "`sh rs, symbol` 形式借用 t1(x6) 作暂存寄存器"},
}

#: libgcc runtime helper prefixes; used to hint at undefined symbols.
_LIBGCC_HELPERS = (
    "__mul", "__div", "__mod", "__udiv", "__umod", "__ashl", "__ashr", "__lshr",
    "__neg", "__cmp", "__ucmp", "__float", "__fix", "__add", "__sub",
    "__eq", "__ne", "__lt", "__le", "__gt", "__ge", "__unord",
    "__clz", "__ctz", "__popcount", "__bswap", "memcpy", "memset", "memmove",
    "memcmp", "strlen", "malloc", "free", "abort",
)


def _undefined_symbol_hint(name: str) -> str:
    """Add a hint when an undefined symbol looks like a compiler runtime helper."""
    base = name.lstrip("_")
    for helper in _LIBGCC_HELPERS:
        if base.startswith(helper.lstrip("_")):
            return ("\n  提示: %s 是编译器运行时辅助函数（libgcc）。"
                    "-nostdlib 下它不会被链接进来。\n"
                    "  规避办法：改写代码避免 64 位乘除/软浮点，"
                    "或改用 -march=rv32im 让它内联成指令，"
                    "或把 libgcc 中对应实现手工加入汇编。" % name)
    return ""
_UNSUPPORTED_MNEMONICS: Dict[str, str] = {
    "fence.i": "fence.i 属于 Zifencei 扩展，RV32I 基础指令集不含它",
    # M extension is supported (see ENCODINGS).
    "csrr": "不支持 CSR 指令（镜像里没有 CSR 状态寄存器的模型）",
    "csrw": "不支持 CSR 指令（镜像里没有 CSR 状态寄存器的模型）",
    "csrs": "不支持 CSR 指令（镜像里没有 CSR 状态寄存器的模型）",
    "csrc": "不支持 CSR 指令（镜像里没有 CSR 状态寄存器的模型）",
    "csrwi": "不支持 CSR 指令（镜像里没有 CSR 状态寄存器的模型）",
    "andn": "Zbb 扩展指令不属于 RV32I",
    "orn": "Zbb 扩展指令不属于 RV32I",
    "xnor": "Zbb 扩展指令不属于 RV32I",
    "sext.b": "Zbb 扩展指令不属于 RV32I",
    "sext.h": "Zbb 扩展指令不属于 RV32I",
    "zext.b": "Zbb 扩展指令不属于 RV32I",
    "zext.h": "Zbb 扩展指令不属于 RV32I",
    "min": "Zbb 扩展指令不属于 RV32I",
    "max": "Zbb 扩展指令不属于 RV32I",
    "amoadd.w": "A 扩展（原子指令）不属于 RV32I",
    "lr.w": "A 扩展（原子指令）不属于 RV32I",
    "sc.w": "A 扩展（原子指令）不属于 RV32I",
}


# ---------------------------------------------------------------------------
# 2. values and expression evaluation
# ---------------------------------------------------------------------------

class Value:
    """Expression evaluation result.

    ``v``      : 32-bit value; undefined symbols count as 0 (layout only).
    ``sym``    : symbol name when the expression is ``symbol + addend``, else None.
    ``addend`` : constant offset added to the symbol.
    """

    __slots__ = ("v", "sym", "addend")

    def __init__(self, v: int, sym: Optional[str] = None, addend: int = 0):
        self.v = v & MASK32
        self.sym = sym
        self.addend = addend

    def __repr__(self) -> str:  # pragma: no cover - debug only
        if self.sym is None:
            return "Value(0x%x)" % self.v
        return "Value(%s%+d)" % (self.sym, self.addend)


_TOK_RE = re.compile(
    r"""
    \s*(?:
      (?P<num>0[xX][0-9a-fA-F]+|0[bB][01]+|0[oO][0-7]+|\d+(?:[fb])?)
    | (?P<chr>'(?:\\.|[^\\'])+')
    | (?P<sym>[A-Za-z_.$][A-Za-z0-9_.$]*)
    | (?P<op><<|>>|[-+*/%&|^~()])
    )""",
    re.VERBOSE,
)


def _tokenize_expr(text: str, line: Optional[int]) -> List[Tuple[str, str]]:
    """Split an expression into tokens (num / chr / sym / op)."""
    toks: List[Tuple[str, str]] = []
    pos = 0
    n = len(text)
    while pos < n:
        if text[pos].isspace():
            pos += 1
            continue
        m = _TOK_RE.match(text, pos)
        if not m:
            raise AsmError(line, "无法解析的表达式片段: %r" % text[pos:])
        pos = m.end()
        kind = m.lastgroup
        assert kind is not None
        toks.append((kind, m.group(kind)))
    return toks


def _parse_char_literal(tok: str, line: Optional[int]) -> int:
    """Parse a gas character constant such as ``'a'``, ``'\\n'`` or ``'\\0'``."""
    body = tok[1:-1]
    if len(body) == 1:
        return ord(body)
    esc = _unescape_string(body, line)
    if len(esc) != 1:
        raise AsmError(line, "字符常量长度非法: %s" % tok)
    return esc[0]


class _ExprParser:
    """Recursive-descent integer expression evaluator (C operator precedence)."""

    def __init__(self, toks: List[Tuple[str, str]], env: "Env", pc: int,
                 line: Optional[int]):
        self.toks = toks
        self.i = 0
        self.env = env
        self.pc = pc
        self.line = line

    def peek(self) -> Optional[Tuple[str, str]]:
        return self.toks[self.i] if self.i < len(self.toks) else None

    def next(self) -> Tuple[str, str]:
        if self.i >= len(self.toks):
            raise AsmError(self.line, "表达式意外结束")
        t = self.toks[self.i]
        self.i += 1
        return t

    def expect(self, op: str) -> None:
        t = self.next()
        if t[1] != op:
            raise AsmError(self.line, "表达式里期望 %r，实际是 %r" % (op, t[1]))

    def parse(self) -> Value:
        v = self.expr_or()
        if self.i != len(self.toks):
            raise AsmError(self.line, "表达式尾部有多余内容: %r"
                           % (self.toks[self.i][1],))
        return v

    def expr_or(self) -> Value:
        v = self.expr_xor()
        while self.peek() == ("op", "|"):
            self.next()
            v = _binop("|", v, self.expr_xor(), self.line)
        return v

    def expr_xor(self) -> Value:
        v = self.expr_and()
        while self.peek() == ("op", "^"):
            self.next()
            v = _binop("^", v, self.expr_and(), self.line)
        return v

    def expr_and(self) -> Value:
        v = self.expr_shift()
        while self.peek() == ("op", "&"):
            self.next()
            v = _binop("&", v, self.expr_shift(), self.line)
        return v

    def expr_shift(self) -> Value:
        v = self.expr_add()
        while True:
            t = self.peek()
            if t in (("op", "<<"), ("op", ">>")):
                self.next()
                v = _binop(t[1], v, self.expr_add(), self.line)
            else:
                return v

    def expr_add(self) -> Value:
        v = self.expr_mul()
        while True:
            t = self.peek()
            if t in (("op", "+"), ("op", "-")):
                self.next()
                v = _binop(t[1], v, self.expr_mul(), self.line)
            else:
                return v

    def expr_mul(self) -> Value:
        v = self.expr_unary()
        while True:
            t = self.peek()
            if t in (("op", "*"), ("op", "/"), ("op", "%")):
                self.next()
                v = _binop(t[1], v, self.expr_unary(), self.line)
            else:
                return v

    def expr_unary(self) -> Value:
        t = self.peek()
        if t == ("op", "-"):
            self.next()
            v = self.expr_unary()
            if v.sym is not None:
                raise AsmError(self.line, "不支持对符号取负: -%s" % v.sym)
            return Value(-v.v)
        if t == ("op", "~"):
            self.next()
            v = self.expr_unary()
            if v.sym is not None:
                raise AsmError(self.line, "不支持对符号取反: ~%s" % v.sym)
            return Value(~v.v)
        if t == ("op", "+"):
            self.next()
            return self.expr_unary()
        return self.expr_atom()

    def expr_atom(self) -> Value:
        kind, text = self.next()
        if kind == "num":
            return Value(self._parse_number(text))
        if kind == "chr":
            return Value(_parse_char_literal(text, self.line))
        if kind == "op" and text == "(":
            v = self.expr_or()
            self.expect(")")
            return v
        if kind == "sym":
            if text == ".":
                return Value(self.pc)
            addr = self.env.lookup(text)
            if addr is None:
                if not self.env.allow_undef:
                    raise AsmError(self.line, "未定义的符号: %s%s"
                                   % (text, _undefined_symbol_hint(text)))
                return Value(0, text, 0)
            return Value(addr)
        raise AsmError(self.line, "表达式里出现意外的记号: %r" % text)

    def _parse_number(self, text: str) -> int:
        t = text.lower()
        if len(t) > 1 and t[-1] in "fb" and t[:-1].isdigit():
            return self.env.local_ref(int(t[:-1]), t[-1], self.pc, self.line)
        if t.startswith("0x"):
            return int(t, 16)
        if t.startswith("0b"):
            return int(t[2:], 2)
        if t.startswith("0o"):
            return int(t[2:], 8)
        if len(t) > 1 and t[0] == "0" and t.isdigit():
            return int(t, 8)
        return int(t, 10)


def _binop(op: str, a: Value, b: Value, line: Optional[int]) -> Value:
    """Binary operation; keeps symbol info when possible (``symbol ± const``)."""
    if a.sym is not None or b.sym is not None:
        if op in ("+", "-"):
            if a.sym and b.sym:
                if a.sym != b.sym:
                    raise AsmError(line, "不支持两个不同符号相减: %s, %s"
                                   % (a.sym, b.sym))
                return Value(a.addend + b.addend if op == "+"
                             else a.addend - b.addend)
            if op == "+":
                if a.sym:
                    return Value(a.v + b.v, a.sym, a.addend + b.v)
                return Value(a.v + b.v, b.sym, b.addend + a.v)
            if a.sym:
                return Value(a.v - b.v, a.sym, a.addend - b.v)
            raise AsmError(line, "不支持 `常数 - 符号` 的表达式")
        raise AsmError(line, "不支持在符号上做 `%s` 运算" % op)
    av, bv = a.v, b.v
    if op == "+":
        return Value(av + bv)
    if op == "-":
        return Value(av - bv)
    if op == "*":
        return Value(av * bv)
    if op == "/":
        if bv == 0:
            raise AsmError(line, "表达式除零")
        return Value(_sdiv(av, bv))
    if op == "%":
        if bv == 0:
            raise AsmError(line, "表达式取模除零")
        return Value(_smod(av, bv))
    if op == "<<":
        return Value(av << (bv & 31))
    if op == ">>":
        return Value(av >> (bv & 31))
    if op == "&":
        return Value(av & bv)
    if op == "|":
        return Value(av | bv)
    if op == "^":
        return Value(av ^ bv)
    raise AsmError(line, "未知运算符: %s" % op)


def _sdiv(a: int, b: int) -> int:
    """32-bit signed division truncated toward zero."""
    sa, sb = _to_s32(a), _to_s32(b)
    q = abs(sa) // abs(sb)
    if (sa < 0) != (sb < 0):
        q = -q
    return q & MASK32


def _smod(a: int, b: int) -> int:
    """32-bit signed remainder; the sign follows the dividend."""
    sa, sb = _to_s32(a), _to_s32(b)
    r = abs(sa) % abs(sb)
    if sa < 0:
        r = -r
    return r & MASK32


def _to_s32(v: int) -> int:
    """Interpret a 32-bit unsigned value as signed."""
    v &= MASK32
    return v - 0x100000000 if v & 0x80000000 else v


def _hi20(value: int) -> int:
    """``%hi``: high 20 bits with the +0x800 carry compensation (as GNU as)."""
    return ((value + 0x800) >> 12) & MASK20


def _lo12(value: int) -> int:
    """``%lo``: signed low 12 bits so that ``(%hi << 12) + %lo == value``."""
    return _to_s32(value) - _to_s32(_hi20(value) << 12)


# ---------------------------------------------------------------------------
# 3. string / comment / statement splitting
# ---------------------------------------------------------------------------

_ESCAPE_MAP = {
    "n": 10, "t": 9, "r": 13, "0": 0, "a": 7, "b": 8, "f": 12, "v": 11,
    "\\": 92, '"': 34, "'": 39, "?": 63,
}


def _unescape_string(body: str, line: Optional[int]) -> bytes:
    """Convert a gas string (quotes excluded) to bytes."""
    out = bytearray()
    i = 0
    n = len(body)
    while i < n:
        c = body[i]
        if c != "\\":
            out.extend(c.encode("utf-8"))
            i += 1
            continue
        i += 1
        if i >= n:
            raise AsmError(line, "字符串以孤立的反斜杠结尾")
        e = body[i]
        i += 1
        if e in _ESCAPE_MAP:
            out.append(_ESCAPE_MAP[e])
        elif e == "x":
            j = i
            while j < n and j < i + 2 and body[j] in "0123456789abcdefABCDEF":
                j += 1
            if j == i:
                raise AsmError(line, "\\x 转义后面缺少 16 进制数字")
            out.append(int(body[i:j], 16) & 0xFF)
            i = j
        elif e in "01234567":
            j = i
            while j < n and j < i + 2 and body[j] in "01234567":
                j += 1
            out.append(int(e + body[i:j], 8) & 0xFF)
            i = j
        else:
            out.extend(e.encode("utf-8"))
    return bytes(out)


def _strip_comment(line: str) -> str:
    """Strip a ``#`` line comment, keeping ``#`` inside string literals."""
    out: List[str] = []
    i = 0
    n = len(line)
    in_str = False
    while i < n:
        c = line[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(line[i + 1])
                i += 2
                continue
            if c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            out.append(c)
            i += 1
            continue
        if c == "#":
            break
        out.append(c)
        i += 1
    return "".join(out)


def _split_statements(text: str) -> List[str]:
    """Split statements on ``;`` (semicolons inside strings do not count)."""
    parts: List[str] = []
    cur: List[str] = []
    in_str = False
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if in_str:
            cur.append(c)
            if c == "\\" and i + 1 < n:
                cur.append(text[i + 1])
                i += 2
                continue
            if c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            cur.append(c)
            i += 1
            continue
        if c == ";":
            parts.append("".join(cur))
            cur = []
            i += 1
            continue
        cur.append(c)
        i += 1
    parts.append("".join(cur))
    return [p for p in parts if p.strip()]


# ---------------------------------------------------------------------------
# 4. environment (symbol lookup, numeric local labels, unresolved records)
# ---------------------------------------------------------------------------

class Env:
    """Context used while encoding instructions.

    ``symtab``        : symbol name -> address
    ``local_defs``    : numeric local label -> [(seq, address)]
    ``allow_undef``   : allow undefined symbols during layout (treated as 0)
    ``relocs``        : unresolved records returned by :func:`assemble_one`
    ``pcrel_map``     : auipc address -> target symbol (for ``%pcrel_lo`` pairing)
    ``warnings``      : collected warnings
    ``seq``           : current item sequence number (numeric label direction)
    ``collect_relocs``: record unresolved symbols in ``relocs`` and warn
                        (off during whole-file layout to avoid noise)
    """

    def __init__(self, symtab: Optional[Dict[str, int]] = None,
                 local_defs: Optional[Dict[int, List[Tuple[int, int]]]] = None,
                 allow_undef: bool = False,
                 pcrel_map: Optional[Dict[int, str]] = None,
                 warnings: Optional[List[str]] = None,
                 collect_relocs: bool = False):
        self.symtab: Dict[str, int] = dict(symtab or {})
        self.local_defs = local_defs if local_defs is not None else {}
        self.allow_undef = allow_undef
        self.relocs: List[Dict[str, Any]] = []
        self.pcrel_map: Dict[int, str] = pcrel_map if pcrel_map is not None else {}
        self.warnings: List[str] = warnings if warnings is not None else []
        self.collect_relocs = collect_relocs
        self.seq = 0

    def lookup(self, name: str) -> Optional[int]:
        return self.symtab.get(name)

    def local_ref(self, num: int, direction: str, pc: int,
                  line: Optional[int]) -> int:
        """Resolve a numeric local label ``1f`` (forward) / ``1b`` (backward)."""
        defs = self.local_defs.get(num)
        if not defs:
            if self.allow_undef:
                return 0
            raise AsmError(line, "找不到数字局部标签 %d%s" % (num, direction))
        if direction == "b":
            best: Optional[int] = None
            for seq, addr in defs:
                if seq < self.seq:
                    best = addr
            if best is None:
                if self.allow_undef:
                    return 0
                raise AsmError(line, "找不到向后的数字局部标签 %db" % num)
            return best
        for seq, addr in defs:
            if seq > self.seq:
                return addr
        if self.allow_undef:
            return 0
        raise AsmError(line, "找不到向前的数字局部标签 %df" % num)

    def record_reloc(self, kind: str, offset: int, size: int, value: Value,
                     line: Optional[int]) -> None:
        """Record an unresolved symbol reference.

        Only incremental use such as :func:`assemble_one` records into
        ``relocs`` and warns; whole-file layout runs with ``allow_undef=True``
        but keeps ``collect_relocs`` off to avoid noise.
        """
        if value.sym is None:
            return
        if not self.collect_relocs:
            return
        self.relocs.append({
            "offset": offset, "size": size, "kind": kind,
            "symbol": value.sym, "addend": value.addend,
        })
        self.warn(line, "符号 %s 尚未定义，已记录未解析项"
                        "（offset=%d, size=%d, kind=%s）"
                  % (value.sym, offset, size, kind))

    def warn(self, line: Optional[int], msg: str) -> None:
        prefix = "第 %d 行: " % line if line is not None else ""
        text = "警告: " + prefix + msg
        if text not in self.warnings:
            self.warnings.append(text)


# ---------------------------------------------------------------------------
# 5. low-level encoding helpers
# ---------------------------------------------------------------------------

def _chk_signed(v: int, bits: int, line: Optional[int], what: str) -> int:
    """Check that ``v`` fits in a ``bits``-wide signed immediate field."""
    lo = -(1 << (bits - 1))
    hi = (1 << (bits - 1)) - 1
    sv = _to_s32(v)
    if not (lo <= sv <= hi):
        raise AsmError(line, "%s 超出 %d 位有符号立即数范围 [%d, %d]: %d"
                       % (what, bits, lo, hi, sv))
    return sv


def _enc_r(opcode: int, funct3: int, funct7: int, rd: int, rs1: int, rs2: int) -> int:
    return ((funct7 & 0x7F) << 25) | ((rs2 & 0x1F) << 20) | ((rs1 & 0x1F) << 15) \
        | ((funct3 & 0x7) << 12) | ((rd & 0x1F) << 7) | (opcode & 0x7F)


def _enc_i(opcode: int, funct3: int, rd: int, rs1: int, imm: int) -> int:
    return ((imm & MASK12) << 20) | ((rs1 & 0x1F) << 15) \
        | ((funct3 & 0x7) << 12) | ((rd & 0x1F) << 7) | (opcode & 0x7F)


def _enc_shift(opcode: int, funct3: int, funct7: int, rd: int, rs1: int,
               shamt: int) -> int:
    return ((funct7 & 0x7F) << 25) | ((shamt & 0x1F) << 20) | ((rs1 & 0x1F) << 15) \
        | ((funct3 & 0x7) << 12) | ((rd & 0x1F) << 7) | (opcode & 0x7F)


def _enc_s(opcode: int, funct3: int, rs1: int, rs2: int, imm: int) -> int:
    i = imm & MASK12
    return (((i >> 5) & 0x7F) << 25) | ((rs2 & 0x1F) << 20) | ((rs1 & 0x1F) << 15) \
        | ((funct3 & 0x7) << 12) | ((i & 0x1F) << 7) | (opcode & 0x7F)


def _enc_b(opcode: int, funct3: int, rs1: int, rs2: int, imm: int) -> int:
    i = imm & 0x1FFF
    return (((i >> 12) & 1) << 31) | (((i >> 5) & 0x3F) << 25) \
        | ((rs2 & 0x1F) << 20) | ((rs1 & 0x1F) << 15) | ((funct3 & 0x7) << 12) \
        | (((i >> 1) & 0xF) << 8) | (((i >> 11) & 1) << 7) | (opcode & 0x7F)


def _enc_u(opcode: int, rd: int, imm20: int) -> int:
    return ((imm20 & MASK20) << 12) | ((rd & 0x1F) << 7) | (opcode & 0x7F)


def _enc_j(opcode: int, rd: int, imm: int) -> int:
    i = imm & 0x1FFFFF
    return (((i >> 20) & 1) << 31) | (((i >> 1) & 0x3FF) << 21) \
        | (((i >> 11) & 1) << 20) | (((i >> 12) & 0xFF) << 12) \
        | ((rd & 0x1F) << 7) | (opcode & 0x7F)


def _w(word: int) -> bytes:
    """32-bit word -> 4 little-endian bytes."""
    return (word & MASK32).to_bytes(4, "little")


def _split_operands(text: str, line: Optional[int]) -> List[str]:
    """Split operands on top-level commas (not inside parentheses/brackets)."""
    ops: List[str] = []
    depth = 0
    cur: List[str] = []
    for c in text:
        if c in "([":
            depth += 1
        elif c in ")]":
            depth -= 1
        if c == "," and depth == 0:
            ops.append("".join(cur).strip())
            cur = []
            continue
        cur.append(c)
    last = "".join(cur).strip()
    if last or ops:
        ops.append(last)
    return [o for o in ops if o != ""]


_RELOC_MODIFIERS = ("%pcrel_hi", "%pcrel_lo", "%hi", "%lo")


def _split_reloc(text: str, line: Optional[int] = None) -> Tuple[str, str]:
    """Split ``%hi(expr)`` / ``%lo(expr)`` / ``%pcrel_hi(expr)`` /
    ``%pcrel_lo(expr)`` into ``(modifier, inner expression)``; without a
    modifier returns ``("", text)``."""
    t = text.strip()
    if not t.startswith("%"):
        return "", t
    low = t.lower()
    for mod in _RELOC_MODIFIERS:
        if low.startswith(mod):
            rest = t[len(mod):].lstrip()
            if not rest.startswith("("):
                raise AsmError(line, "重定位修饰符 %s 后必须跟括号表达式: %r"
                               % (mod, text))
            depth = 0
            for idx, c in enumerate(rest):
                if c == "(":
                    depth += 1
                elif c == ")":
                    depth -= 1
                    if depth == 0:
                        inner = rest[1:idx].strip()
                        tail = rest[idx + 1:].strip()
                        if tail:
                            raise AsmError(line, "重定位修饰符 %s 之后有多余内容: %r"
                                           % (mod, tail))
                        return mod, inner
            raise AsmError(line, "重定位修饰符 %s 的括号不匹配: %r" % (mod, text))
    raise AsmError(line, "不支持的重定位修饰符: %r（本工具只支持 "
                         "%%hi/%%lo/%%pcrel_hi/%%pcrel_lo）" % text)


def _eval(env: Env, pc: int, text: str, line: Optional[int] = None) -> Value:
    """Evaluate an expression text at `pc`.

    Tokenizes `text` (an empty expression raises :class:`AsmError`), then runs
    the recursive-descent parser with `env` for symbol lookup.  Returns a
    :class:`Value` carrying the numeric result and any symbol/addend info.
    """
    toks = _tokenize_expr(text, line)
    if not toks:
        raise AsmError(line, "空的表达式")
    return _ExprParser(toks, env, pc, line).parse()


def _imm_operand(env: Env, pc: int, text: str, line: Optional[int]
                 ) -> Tuple[str, Value, int]:
    """Parse an immediate operand.

    Returns ``(modifier, Value, number)`` where modifier is one of ``""`` /
    ``%hi`` / ``%lo`` / ``%pcrel_hi`` / ``%pcrel_lo`` and number is the
    instruction field value already adjusted for the modifier.
    """
    mod, inner = _split_reloc(text, line)
    try:
        val = _eval(env, pc, inner, line)
    except AsmError as e:
        if e.line is None:
            e.line = line
        raise
    if mod == "":
        return mod, val, _to_s32(val.v)
    if mod == "%hi":
        return mod, val, _hi20(val.v)
    if mod == "%lo":
        return mod, val, _lo12(val.v)
    if mod == "%pcrel_hi":
        return mod, val, _hi20(val.v - pc)
    # %pcrel_lo(label): label points at an auipc whose target is the real symbol
    auipc_pc = val.v
    if env.allow_undef and val.sym is not None:
        return mod, val, 0
    target = env.pcrel_map.get(auipc_pc)
    if target is None:
        if env.allow_undef:
            return mod, val, 0
        raise AsmError(line, "%%pcrel_lo(%s) 找不到地址 0x%x 处配对的 auipc"
                       % (inner, auipc_pc))
    taddr = env.lookup(target)
    if taddr is None:
        if env.allow_undef:
            return mod, val, 0
        raise AsmError(line, "未定义的符号: %s%s"
                       % (target, _undefined_symbol_hint(target)))
    return mod, val, _lo12(taddr - auipc_pc)


_MEM_OPERAND_RE = re.compile(r"^(.*)\(([^()]*)\)$", re.S)


def _mem_operand(env: Env, pc: int, text: str, line: Optional[int]
                 ) -> Tuple[int, str, Value, int]:
    """Parse an ``imm(rs1)`` address operand; returns ``(rs1, modifier, Value, number)``."""
    m = _MEM_OPERAND_RE.match(text.strip())
    if not m:
        raise AsmError(line, "期望 `偏移(基址寄存器)` 形式，实际是 %r" % text)
    off_text = m.group(1).strip()
    try:
        rs = reg_number(m.group(2).strip())
    except AsmError:
        raise AsmError(line, "%r 里的基址不是合法寄存器" % text)
    if off_text == "":
        off_text = "0"
    mod, val, num = _imm_operand(env, pc, off_text, line)
    return rs, mod, val, num


def _pcrel_pair(env: Env, pc: int, target_text: str, line: Optional[int]
                ) -> Tuple[int, int, Value]:
    """Compute ``auipc rd, hi`` plus the PC-relative 12-bit ``lo`` field of the next instruction."""
    mod, val, _num = _imm_operand(env, pc, target_text, line)
    if mod not in ("", "%pcrel_hi"):
        raise AsmError(line, "这里只支持普通符号或 %%pcrel_hi(...)，实际是 %s" % mod)
    util = _to_s32(val.v)
    return _hi20(util - pc), _lo12(util - pc), val


# ---------------------------------------------------------------------------
# 6. instruction encoders
# ---------------------------------------------------------------------------
# Encoder signature: (instr, env, pc) -> bytes

def _r_ops(instr: "InstrItem") -> Tuple[int, int, int]:
    if len(instr.ops) != 3:
        raise AsmError(instr.line, "指令 %s 需要 3 个操作数" % instr.mnem)
    return (reg_number(instr.ops[0]), reg_number(instr.ops[1]),
            reg_number(instr.ops[2]))


def _enc_branch(instr: "InstrItem", env: Env, pc: int, funct3: int,
                rs1: int, rs2: int, target_text: str) -> bytes:
    """Encode a conditional branch; out-of-range targets expand to reversed branch + jal."""
    mod, val, _num = _imm_operand(env, pc, target_text, instr.line)
    if mod:
        raise AsmError(instr.line, "分支目标不支持重定位修饰符 %s" % mod)
    if val.sym is not None:
        # layout pass: symbol unknown yet, estimate 4 bytes
        if env.allow_undef:
            return _w(_enc_b(0x63, funct3, rs1, rs2, 0))
        raise AsmError(instr.line, "未定义的符号: %s%s"
                       % (val.sym, _undefined_symbol_hint(val.sym)))
    off = _to_s32(val.v - pc)
    if off % 2 != 0:
        raise AsmError(instr.line, "分支目标未按 2 字节对齐（偏移 %d）" % off)
    if -4096 <= off <= 4094:
        return _w(_enc_b(0x63, funct3, rs1, rs2, off))
    inv = {0: 1, 1: 0, 4: 5, 5: 4, 6: 7, 7: 6}[funct3]
    jal_off = off - 4
    if not (-0x100000 <= jal_off <= 0xFFFFE):
        raise AsmError(instr.line,
                       "分支目标过远（偏移 %d），连 jal 的 ±1MiB 范围都超出；"
                       "请缩小镜像或拆分函数" % off)
    env.warn(instr.line, "条件分支目标偏移 %d 超出 ±4KiB，已自动展开为"
                         "「反向分支 + jal」" % off)
    return _w(_enc_b(0x63, inv, rs1, rs2, 8)) + _w(_enc_j(0x6F, 0, jal_off))


def _enc_jal(instr: "InstrItem", env: Env, pc: int, rd: int,
             target_text: str) -> bytes:
    mod, val, _num = _imm_operand(env, pc, target_text, instr.line)
    if mod:
        raise AsmError(instr.line, "跳转目标不支持重定位修饰符 %s" % mod)
    if val.sym is not None:
        if env.allow_undef:
            return _w(_enc_j(0x6F, rd, 0))
        raise AsmError(instr.line, "未定义的符号: %s%s"
                       % (val.sym, _undefined_symbol_hint(val.sym)))
    off = _to_s32(val.v - pc)
    if off % 2 != 0:
        raise AsmError(instr.line, "跳转目标未按 2 字节对齐（偏移 %d）" % off)
    if not (-0x100000 <= off <= 0xFFFFE):
        raise AsmError(instr.line,
                       "跳转目标过远（偏移 %d），超出 jal 的 ±1MiB 范围" % off)
    return _w(_enc_j(0x6F, rd, off))


def _e_u(instr: "InstrItem", env: Env, pc: int) -> bytes:
    """``lui`` / ``auipc``.

    Immediate semantics match GNU as: the raw 20-bit field value (0..0xFFFFF),
    no shifting; ``lui a0, 0x12345`` yields ``0x12345000``.
    """
    e = ENCODINGS[instr.mnem]
    if len(instr.ops) != 2:
        raise AsmError(instr.line, "指令 %s 需要 2 个操作数" % instr.mnem)
    rd = reg_number(instr.ops[0])
    mod, val, num = _imm_operand(env, pc, instr.ops[1], instr.line)
    if mod in ("%hi", "%pcrel_hi"):
        imm20 = num & MASK20
    elif mod in ("%lo", "%pcrel_lo"):
        raise AsmError(instr.line, "%s 的立即数应用 %%hi(...)/%%pcrel_hi(...)，"
                                   "而不是 %s" % (instr.mnem, mod))
    else:
        raw = _to_s32(val.v)
        if not (0 <= raw <= MASK20):
            raise AsmError(instr.line,
                           "%s 的立即数必须是 0..0xFFFFF 范围内的 20 位字段值"
                           "（gas 语义：不做移位，直接填字段），实际是 %d"
                           % (instr.mnem, raw))
        imm20 = raw
    env.record_reloc("hi20", pc, 4, val, instr.line)
    return _w(_enc_u(e["opcode"], rd, imm20))


def _e_jal(instr: "InstrItem", env: Env, pc: int) -> bytes:
    ops = instr.ops
    if len(ops) == 1:
        return _enc_jal(instr, env, pc, 1, ops[0])
    if len(ops) == 2:
        return _enc_jal(instr, env, pc, reg_number(ops[0]), ops[1])
    raise AsmError(instr.line, "jal 需要 1 或 2 个操作数")


def _e_jalr(instr: "InstrItem", env: Env, pc: int) -> bytes:
    ops = instr.ops
    if len(ops) == 1:
        # jalr rs1  ==  jalr ra, rs1, 0
        return _w(_enc_i(0x67, 0, 1, reg_number(ops[0]), 0))
    if len(ops) == 2:
        a, b = ops[0].strip(), ops[1].strip()
        if "(" in b:
            rs1, mod, val, num = _mem_operand(env, pc, b, instr.line)
            if mod not in ("", "%lo", "%pcrel_lo"):
                raise AsmError(instr.line, "jalr 的偏移不支持 %s" % mod)
            env.record_reloc("lo12_i", pc, 4, val, instr.line)
            return _w(_enc_i(0x67, 0, reg_number(a), rs1,
                             _chk_signed(num, 12, instr.line, "jalr 偏移")))
        return _w(_enc_i(0x67, 0, reg_number(a), reg_number(b), 0))
    if len(ops) == 3:
        rd = reg_number(ops[0])
        rs1 = reg_number(ops[1])
        mod, val, num = _imm_operand(env, pc, ops[2], instr.line)
        if mod not in ("", "%lo", "%pcrel_lo"):
            raise AsmError(instr.line, "jalr 的偏移不支持 %s" % mod)
        env.record_reloc("lo12_i", pc, 4, val, instr.line)
        return _w(_enc_i(0x67, 0, rd, rs1,
                         _chk_signed(num, 12, instr.line, "jalr 偏移")))
    raise AsmError(instr.line, "jalr 操作数个数非法")


def _e_r(instr: "InstrItem", env: Env, pc: int) -> bytes:
    e = ENCODINGS[instr.mnem]
    rd, rs1, rs2 = _r_ops(instr)
    return _w(_enc_r(e["opcode"], e["funct3"], e["funct7"] or 0, rd, rs1, rs2))


def _e_i_arith(instr: "InstrItem", env: Env, pc: int) -> bytes:
    e = ENCODINGS[instr.mnem]
    if len(instr.ops) != 3:
        raise AsmError(instr.line, "指令 %s 需要 3 个操作数" % instr.mnem)
    rd = reg_number(instr.ops[0])
    rs1 = reg_number(instr.ops[1])
    mod, val, num = _imm_operand(env, pc, instr.ops[2], instr.line)
    if mod == "%hi":
        raise AsmError(instr.line, "%s 的立即数应使用 %%lo(...)，不是 %%hi(...)"
                       % instr.mnem)
    env.record_reloc("lo12_i", pc, 4, val, instr.line)
    imm = _chk_signed(num, 12, instr.line, "%s 立即数" % instr.mnem)
    return _w(_enc_i(e["opcode"], e["funct3"], rd, rs1, imm))


def _e_shift_imm(instr: "InstrItem", env: Env, pc: int) -> bytes:
    e = ENCODINGS[instr.mnem]
    if len(instr.ops) != 3:
        raise AsmError(instr.line, "指令 %s 需要 3 个操作数" % instr.mnem)
    rd = reg_number(instr.ops[0])
    rs1 = reg_number(instr.ops[1])
    mod, val, _num = _imm_operand(env, pc, instr.ops[2], instr.line)
    if mod:
        raise AsmError(instr.line, "%s 不支持重定位修饰符 %s" % (instr.mnem, mod))
    sh = _to_s32(val.v)
    if not (0 <= sh <= 31):
        raise AsmError(instr.line, "%s 的移位数必须在 [0,31] 内: %d"
                       % (instr.mnem, sh))
    return _w(_enc_shift(e["opcode"], e["funct3"], e["funct7"] or 0, rd, rs1, sh))


def _looks_like_symbol(text: str) -> bool:
    """Roughly decide whether an operand is a symbol form rather than ``imm(rs)``."""
    return any(c.isalpha() or c in "_.$%" for c in text)


def _e_load(instr: "InstrItem", env: Env, pc: int) -> bytes:
    e = ENCODINGS[instr.mnem]
    if len(instr.ops) != 2:
        raise AsmError(instr.line, "指令 %s 需要 2 个操作数" % instr.mnem)
    rd = reg_number(instr.ops[0])
    op2 = instr.ops[1].strip()
    if "(" in op2:
        rs1, mod, val, num = _mem_operand(env, pc, op2, instr.line)
        if mod == "%hi":
            raise AsmError(instr.line, "%s 的偏移应使用 %%lo(...)" % instr.mnem)
        env.record_reloc("lo12_i", pc, 4, val, instr.line)
        imm = _chk_signed(num, 12, instr.line, "%s 偏移" % instr.mnem)
        return _w(_enc_i(e["opcode"], e["funct3"], rd, rs1, imm))
    # pseudo form `lw rd, symbol`: auipc rd + load rd, lo(rd)
    if not _looks_like_symbol(op2):
        raise AsmError(instr.line,
                       "%s 的第二个操作数既不是 `imm(rs1)` 也不是符号: %r"
                       % (instr.mnem, op2))
    hi, lo, val = _pcrel_pair(env, pc, op2, instr.line)
    env.record_reloc("pcrel_hi20", pc, 8, val, instr.line)
    return _w(_enc_u(0x17, rd, hi)) + _w(_enc_i(e["opcode"], e["funct3"], rd, rd, lo))


def _e_store(instr: "InstrItem", env: Env, pc: int) -> bytes:
    e = ENCODINGS[instr.mnem]
    if len(instr.ops) != 2:
        raise AsmError(instr.line, "指令 %s 需要 2 个操作数" % instr.mnem)
    rs2 = reg_number(instr.ops[0])
    op2 = instr.ops[1].strip()
    if "(" in op2:
        rs1, mod, val, num = _mem_operand(env, pc, op2, instr.line)
        if mod == "%hi":
            raise AsmError(instr.line, "%s 的偏移应使用 %%lo(...)" % instr.mnem)
        env.record_reloc("lo12_s", pc, 4, val, instr.line)
        imm = _chk_signed(num, 12, instr.line, "%s 偏移" % instr.mnem)
        return _w(_enc_s(e["opcode"], e["funct3"], rs1, rs2, imm))
    # pseudo form `sw rs, symbol`: needs a scratch register, uses t1(x6)
    if not _looks_like_symbol(op2):
        raise AsmError(instr.line,
                       "%s 的第二个操作数既不是 `imm(rs1)` 也不是符号: %r"
                       % (instr.mnem, op2))
    env.warn(instr.line, "%s %s, %s 需要暂存寄存器，已使用 t1(x6) 计算地址"
             % (instr.mnem, instr.ops[0], op2))
    hi, lo, val = _pcrel_pair(env, pc, op2, instr.line)
    env.record_reloc("pcrel_hi20", pc, 8, val, instr.line)
    return _w(_enc_u(0x17, 6, hi)) + _w(_enc_s(e["opcode"], e["funct3"], 6, rs2, lo))


def _e_branch(instr: "InstrItem", env: Env, pc: int) -> bytes:
    e = ENCODINGS[instr.mnem]
    if len(instr.ops) != 3:
        raise AsmError(instr.line, "指令 %s 需要 3 个操作数" % instr.mnem)
    rs1 = reg_number(instr.ops[0])
    rs2 = reg_number(instr.ops[1])
    return _enc_branch(instr, env, pc, e["funct3"], rs1, rs2, instr.ops[2])


def _fence_mask(text: str, line: Optional[int]) -> int:
    t = text.strip().lower()
    if t in ("", "0"):
        return 0
    mask = 0
    for c in t:
        if c == "i":
            mask |= 8
        elif c == "o":
            mask |= 4
        elif c == "r":
            mask |= 2
        elif c == "w":
            mask |= 1
        else:
            raise AsmError(line, "fence 操作数字母非法: %r（只允许 i/o/r/w）" % c)
    return mask


def _e_fence(instr: "InstrItem", env: Env, pc: int) -> bytes:
    """``fence [pred], [succ]`` where the letters are i/o/r/w."""
    if not instr.ops:
        return _w(_enc_i(0x0F, 0, 0, 0, 0x0FF))
    if len(instr.ops) == 1:
        pred_txt = succ_txt = instr.ops[0]
    elif len(instr.ops) == 2:
        pred_txt, succ_txt = instr.ops
    else:
        raise AsmError(instr.line, "fence 操作数个数非法")
    imm = ((_fence_mask(pred_txt, instr.line) & 0xF) << 4) \
        | (_fence_mask(succ_txt, instr.line) & 0xF)
    return _w(_enc_i(0x0F, 0, 0, 0, imm))


# --- pseudo instructions ---

def _p_nop(instr: "InstrItem", env: Env, pc: int) -> bytes:
    return _w(_enc_i(0x13, 0, 0, 0, 0))


def _p_li(instr: "InstrItem", env: Env, pc: int) -> bytes:
    if len(instr.ops) != 2:
        raise AsmError(instr.line, "li 需要 2 个操作数")
    rd = reg_number(instr.ops[0])
    mod, val, _num = _imm_operand(env, pc, instr.ops[1], instr.line)
    if mod:
        raise AsmError(instr.line, "li 不支持重定位修饰符 %s" % mod)
    env.record_reloc("abs32", pc, 4, val, instr.line)
    v = _to_s32(val.v)
    if -2048 <= v <= 2047:
        return _w(_enc_i(0x13, 0, rd, 0, v))
    lo = _lo12(val.v)
    hi = _hi20(val.v)
    if lo == 0:
        return _w(_enc_u(0x37, rd, hi))
    return _w(_enc_u(0x37, rd, hi)) + _w(_enc_i(0x13, 0, rd, rd, lo))


def _p_mv(instr: "InstrItem", env: Env, pc: int) -> bytes:
    if len(instr.ops) != 2:
        raise AsmError(instr.line, "mv 需要 2 个操作数")
    return _w(_enc_i(0x13, 0, reg_number(instr.ops[0]),
                     reg_number(instr.ops[1]), 0))


def _p_not(instr: "InstrItem", env: Env, pc: int) -> bytes:
    if len(instr.ops) != 2:
        raise AsmError(instr.line, "not 需要 2 个操作数")
    return _w(_enc_i(0x13, 4, reg_number(instr.ops[0]),
                     reg_number(instr.ops[1]), -1))


def _p_neg(instr: "InstrItem", env: Env, pc: int) -> bytes:
    if len(instr.ops) != 2:
        raise AsmError(instr.line, "neg 需要 2 个操作数")
    return _w(_enc_r(0x33, 0, 0x20, reg_number(instr.ops[0]), 0,
                     reg_number(instr.ops[1])))


def _p_seqz(instr: "InstrItem", env: Env, pc: int) -> bytes:
    if len(instr.ops) != 2:
        raise AsmError(instr.line, "seqz 需要 2 个操作数")
    return _w(_enc_i(0x13, 3, reg_number(instr.ops[0]), reg_number(instr.ops[1]), 1))


def _p_snez(instr: "InstrItem", env: Env, pc: int) -> bytes:
    if len(instr.ops) != 2:
        raise AsmError(instr.line, "snez 需要 2 个操作数")
    return _w(_enc_r(0x33, 3, 0, reg_number(instr.ops[0]), 0,
                     reg_number(instr.ops[1])))


def _p_sltz(instr: "InstrItem", env: Env, pc: int) -> bytes:
    if len(instr.ops) != 2:
        raise AsmError(instr.line, "sltz 需要 2 个操作数")
    return _w(_enc_r(0x33, 2, 0, reg_number(instr.ops[0]),
                     reg_number(instr.ops[1]), 0))


def _p_sgtz(instr: "InstrItem", env: Env, pc: int) -> bytes:
    if len(instr.ops) != 2:
        raise AsmError(instr.line, "sgtz 需要 2 个操作数")
    return _w(_enc_r(0x33, 2, 0, reg_number(instr.ops[0]), 0,
                     reg_number(instr.ops[1])))


def _p_sgt_common(instr: "InstrItem", funct3: int) -> bytes:
    """``sgt/sgtu rd, rs, rt``: swap operands and encode as ``slt/sltu``.

    gcc -O2 emits ``sgt`` / ``sgtu`` directly for ``a > b``, so the assembler
    must accept them as gas does.
    """
    if len(instr.ops) != 3:
        raise AsmError(instr.line, "%s 需要 3 个操作数" % instr.mnem)
    return _w(_enc_r(0x33, funct3, 0, reg_number(instr.ops[0]),
                     reg_number(instr.ops[2]), reg_number(instr.ops[1])))


def _p_sgt(instr: "InstrItem", env: Env, pc: int) -> bytes:
    return _p_sgt_common(instr, 2)


def _p_sgtu(instr: "InstrItem", env: Env, pc: int) -> bytes:
    return _p_sgt_common(instr, 3)


def _p_branch_zero(instr: "InstrItem", env: Env, pc: int, funct3: int,
                   zero_on_left: bool) -> bytes:
    """``xxz rs, label`` form: place ``x0`` on the left or right operand."""
    if len(instr.ops) != 2:
        raise AsmError(instr.line, "指令 %s 需要 2 个操作数" % instr.mnem)
    rs = reg_number(instr.ops[0])
    rs1, rs2 = (0, rs) if zero_on_left else (rs, 0)
    return _enc_branch(instr, env, pc, funct3, rs1, rs2, instr.ops[1])


def _p_beqz(instr: "InstrItem", env: Env, pc: int) -> bytes:
    return _p_branch_zero(instr, env, pc, 0, False)


def _p_bnez(instr: "InstrItem", env: Env, pc: int) -> bytes:
    return _p_branch_zero(instr, env, pc, 1, False)


def _p_blez(instr: "InstrItem", env: Env, pc: int) -> bytes:
    return _p_branch_zero(instr, env, pc, 5, True)    # bge x0, rs


def _p_bgez(instr: "InstrItem", env: Env, pc: int) -> bytes:
    return _p_branch_zero(instr, env, pc, 5, False)   # bge rs, x0


def _p_bltz(instr: "InstrItem", env: Env, pc: int) -> bytes:
    return _p_branch_zero(instr, env, pc, 4, False)   # blt rs, x0


def _p_bgtz(instr: "InstrItem", env: Env, pc: int) -> bytes:
    return _p_branch_zero(instr, env, pc, 4, True)    # blt x0, rs


def _p_branch_swap(instr: "InstrItem", env: Env, pc: int, funct3: int) -> bytes:
    """``bgt/ble/bgtu/bleu``: swap both register operands to a base branch."""
    if len(instr.ops) != 3:
        raise AsmError(instr.line, "指令 %s 需要 3 个操作数" % instr.mnem)
    rs1 = reg_number(instr.ops[0])
    rs2 = reg_number(instr.ops[1])
    return _enc_branch(instr, env, pc, funct3, rs2, rs1, instr.ops[2])


def _p_bgt(instr: "InstrItem", env: Env, pc: int) -> bytes:
    return _p_branch_swap(instr, env, pc, 4)    # blt rs2, rs1


def _p_ble(instr: "InstrItem", env: Env, pc: int) -> bytes:
    return _p_branch_swap(instr, env, pc, 5)    # bge rs2, rs1


def _p_bgtu(instr: "InstrItem", env: Env, pc: int) -> bytes:
    return _p_branch_swap(instr, env, pc, 6)    # bltu rs2, rs1


def _p_bleu(instr: "InstrItem", env: Env, pc: int) -> bytes:
    return _p_branch_swap(instr, env, pc, 7)    # bgeu rs2, rs1


def _p_j(instr: "InstrItem", env: Env, pc: int) -> bytes:
    if len(instr.ops) != 1:
        raise AsmError(instr.line, "j 需要 1 个操作数")
    return _enc_jal(instr, env, pc, 0, instr.ops[0])


def _p_jr(instr: "InstrItem", env: Env, pc: int) -> bytes:
    if len(instr.ops) != 1:
        raise AsmError(instr.line, "jr 需要 1 个操作数")
    return _w(_enc_i(0x67, 0, 0, reg_number(instr.ops[0]), 0))


def _p_ret(instr: "InstrItem", env: Env, pc: int) -> bytes:
    return _w(_enc_i(0x67, 0, 0, 1, 0))


def _p_call(instr: "InstrItem", env: Env, pc: int) -> bytes:
    if len(instr.ops) != 1:
        raise AsmError(instr.line, "call 需要 1 个操作数")
    hi, lo, val = _pcrel_pair(env, pc, instr.ops[0], instr.line)
    env.record_reloc("pcrel_hi20", pc, 8, val, instr.line)
    return _w(_enc_u(0x17, 1, hi)) + _w(_enc_i(0x67, 0, 1, 1, lo))


def _p_tail(instr: "InstrItem", env: Env, pc: int) -> bytes:
    if len(instr.ops) != 1:
        raise AsmError(instr.line, "tail 需要 1 个操作数")
    hi, lo, val = _pcrel_pair(env, pc, instr.ops[0], instr.line)
    env.record_reloc("pcrel_hi20", pc, 8, val, instr.line)
    return _w(_enc_u(0x17, 6, hi)) + _w(_enc_i(0x67, 0, 0, 6, lo))


def _p_la(instr: "InstrItem", env: Env, pc: int) -> bytes:
    if len(instr.ops) != 2:
        raise AsmError(instr.line, "%s 需要 2 个操作数" % instr.mnem)
    rd = reg_number(instr.ops[0])
    hi, lo, val = _pcrel_pair(env, pc, instr.ops[1], instr.line)
    env.record_reloc("pcrel_hi20", pc, 8, val, instr.line)
    return _w(_enc_u(0x17, rd, hi)) + _w(_enc_i(0x13, 0, rd, rd, lo))


#: mnemonic -> encoder
_ENCODERS: Dict[str, Callable[["InstrItem", Env, int], bytes]] = {
    "lui": _e_u, "auipc": _e_u,
    "jal": _e_jal, "jalr": _e_jalr,
    "beq": _e_branch, "bne": _e_branch, "blt": _e_branch, "bge": _e_branch,
    "bltu": _e_branch, "bgeu": _e_branch,
    "lb": _e_load, "lh": _e_load, "lw": _e_load, "lbu": _e_load, "lhu": _e_load,
    "sb": _e_store, "sh": _e_store, "sw": _e_store,
    "addi": _e_i_arith, "slti": _e_i_arith, "sltiu": _e_i_arith,
    "xori": _e_i_arith, "ori": _e_i_arith, "andi": _e_i_arith,
    "slli": _e_shift_imm, "srli": _e_shift_imm, "srai": _e_shift_imm,
    "add": _e_r, "sub": _e_r, "sll": _e_r, "slt": _e_r, "sltu": _e_r,
    "xor": _e_r, "srl": _e_r, "sra": _e_r, "or": _e_r, "and": _e_r,
    # M extension (funct7=0x01).
    "mul": _e_r, "mulh": _e_r, "mulhsu": _e_r, "mulhu": _e_r,
    "div": _e_r, "divu": _e_r, "rem": _e_r, "remu": _e_r,
    "fence": _e_fence,
    "ecall": lambda i, e, p: _w(0x00000073),
    "ebreak": lambda i, e, p: _w(0x00100073),
    # pseudo instructions
    "nop": _p_nop, "li": _p_li, "mv": _p_mv, "not": _p_not, "neg": _p_neg,
    "seqz": _p_seqz, "snez": _p_snez, "sltz": _p_sltz, "sgtz": _p_sgtz,
    "sgt": _p_sgt, "sgtu": _p_sgtu,
    "beqz": _p_beqz, "bnez": _p_bnez, "blez": _p_blez, "bgez": _p_bgez,
    "bltz": _p_bltz, "bgtz": _p_bgtz,
    "bgt": _p_bgt, "ble": _p_ble, "bgtu": _p_bgtu, "bleu": _p_bleu,
    "j": _p_j, "jr": _p_jr, "ret": _p_ret,
    "call": _p_call, "tail": _p_tail, "la": _p_la, "lla": _p_la,
}


# ---------------------------------------------------------------------------
# 7. item model
# ---------------------------------------------------------------------------

class Item:
    """An item inside a section; ``size`` is filled during layout."""

    __slots__ = ("line", "size")

    def __init__(self, line: int):
        self.line = line
        self.size = 0

    def layout(self, env: Env, pc: int) -> int:
        """Return item length (called during layout; symbols may be undefined)."""
        raise NotImplementedError

    def encode(self, env: Env, pc: int) -> bytes:
        """Return item bytes (called during emission; all symbols are defined)."""
        raise NotImplementedError

    def __repr__(self) -> str:  # pragma: no cover - debug only
        return "<%s line=%d size=%d>" % (type(self).__name__, self.line, self.size)


class LabelItem(Item):
    """``name:`` or numeric local label ``1:``."""

    __slots__ = ("name", "numeric")

    def __init__(self, line: int, name: Optional[str],
                 numeric: Optional[int] = None):
        super().__init__(line)
        self.name = name
        self.numeric = numeric

    def layout(self, env: Env, pc: int) -> int:
        return 0

    def encode(self, env: Env, pc: int) -> bytes:
        return b""


class SetItem(Item):
    """``.set`` / ``.equ`` / ``.equiv name, expr``."""

    __slots__ = ("name", "expr")

    def __init__(self, line: int, name: str, expr: str):
        super().__init__(line)
        self.name = name
        self.expr = expr

    def layout(self, env: Env, pc: int) -> int:
        return 0

    def encode(self, env: Env, pc: int) -> bytes:
        return b""

    def value(self, env: Env, pc: int) -> int:
        return _eval(env, pc, self.expr, self.line).v


class SizeItem(Item):
    """``.size name, expr``: records the position for computing ``.-name``."""

    __slots__ = ("name", "expr")

    def __init__(self, line: int, name: str, expr: str):
        super().__init__(line)
        self.name = name
        self.expr = expr

    def layout(self, env: Env, pc: int) -> int:
        return 0

    def encode(self, env: Env, pc: int) -> bytes:
        return b""


class MetaItem(Item):
    """Metadata items such as ``.type``/``.globl``/``.local`` (no space)."""

    __slots__ = ("kind", "name", "arg")

    def __init__(self, line: int, kind: str, name: str, arg: str = ""):
        super().__init__(line)
        self.kind = kind
        self.name = name
        self.arg = arg

    def layout(self, env: Env, pc: int) -> int:
        return 0

    def encode(self, env: Env, pc: int) -> bytes:
        return b""


class InstrItem(Item):
    """One instruction or instruction pseudo-op."""

    __slots__ = ("mnem", "ops", "text")

    def __init__(self, line: int, mnem: str, ops: List[str], text: str):
        super().__init__(line)
        self.mnem = mnem
        self.ops = ops
        self.text = text

    def layout(self, env: Env, pc: int) -> int:
        # layout and emission share the encoders; layout just sets allow_undef=True
        return len(self._do(env, pc))

    def encode(self, env: Env, pc: int) -> bytes:
        return self._do(env, pc)

    def _do(self, env: Env, pc: int) -> bytes:
        if pc % 4 != 0:
            raise AsmError(self.line, "指令 `%s` 的地址 0x%x 未按 4 字节对齐"
                           % (self.text, pc))
        fn = _ENCODERS.get(self.mnem)
        if fn is None:  # already rejected during parsing; safety net
            hint = _UNSUPPORTED_MNEMONICS.get(self.mnem)
            if hint:
                raise AsmError(self.line, "不支持的指令 %r：%s" % (self.mnem, hint))
            raise AsmError(self.line, "未知指令: %r" % self.mnem)
        out = fn(self, env, pc)
        if len(out) % 2 != 0:
            raise AsmError(self.line, "内部错误：指令编码长度 %d 不是 2 的倍数"
                           % len(out))
        return out


class DataItem(Item):
    """``.byte/.half/.word/.quad`` etc. (one directive may take several values)."""

    __slots__ = ("unit", "exprs", "directive")

    def __init__(self, line: int, unit: int, exprs: List[str], directive: str):
        super().__init__(line)
        self.unit = unit
        self.exprs = exprs
        self.directive = directive

    def layout(self, env: Env, pc: int) -> int:
        return self.unit * len(self.exprs)

    def encode(self, env: Env, pc: int) -> bytes:
        out = bytearray()
        mask = (1 << (self.unit * 8)) - 1
        for i, ex in enumerate(self.exprs):
            mod, val, _num = _imm_operand(env, pc + i * self.unit, ex, self.line)
            if mod:
                raise AsmError(self.line, "%s 的值不支持重定位修饰符 %s"
                               % (self.directive, mod))
            env.record_reloc("abs%d" % (self.unit * 8), pc + i * self.unit,
                             self.unit, val, self.line)
            out.extend((val.v & mask).to_bytes(self.unit, "little"))
        return bytes(out)


class FloatItem(Item):
    """``.float`` / ``.double``: IEEE 754 constants (soft-float targets may emit them)."""

    __slots__ = ("fmt", "exprs", "directive")

    def __init__(self, line: int, fmt: str, exprs: List[str], directive: str):
        super().__init__(line)
        self.fmt = fmt
        self.exprs = exprs
        self.directive = directive

    def _unit(self) -> int:
        return 4 if self.fmt == "f" else 8

    def layout(self, env: Env, pc: int) -> int:
        return self._unit() * len(self.exprs)

    def encode(self, env: Env, pc: int) -> bytes:
        out = bytearray()
        for ex in self.exprs:
            try:
                num = _parse_float_literal(ex)
            except ValueError:
                raise AsmError(self.line, "%s 无法解析浮点常量: %r"
                               % (self.directive, ex))
            out.extend(struct.pack("<f" if self.fmt == "f" else "<d", num))
        return bytes(out)


def _parse_float_literal(text: str) -> float:
    t = text.strip().lower()
    if t.startswith("0x"):
        return float(int(t, 16))
    return float(t)


class StrItem(Item):
    """``.string`` / ``.asciz`` / ``.ascii``."""

    __slots__ = ("data",)

    def __init__(self, line: int, data: bytes):
        super().__init__(line)
        self.data = data

    def layout(self, env: Env, pc: int) -> int:
        return len(self.data)

    def encode(self, env: Env, pc: int) -> bytes:
        return self.data


class SpaceItem(Item):
    """``.zero`` / ``.space`` / ``.skip``."""

    __slots__ = ("count_expr", "fill_expr", "directive")

    def __init__(self, line: int, count_expr: str, fill_expr: Optional[str],
                 directive: str):
        super().__init__(line)
        self.count_expr = count_expr
        self.fill_expr = fill_expr
        self.directive = directive

    def _count(self, env: Env, pc: int) -> int:
        v = _eval(env, pc, self.count_expr, self.line)
        if v.sym is not None and not env.allow_undef:
            raise AsmError(self.line, "%s 的长度不能引用未定义符号" % self.directive)
        n = _to_s32(v.v)
        if n < 0:
            raise AsmError(self.line, "%s 的长度为负: %d" % (self.directive, n))
        return n

    def layout(self, env: Env, pc: int) -> int:
        return self._count(env, pc)

    def encode(self, env: Env, pc: int) -> bytes:
        n = self._count(env, pc)
        if self.fill_expr is None:
            return b"\x00" * n
        fill = _eval(env, pc, self.fill_expr, self.line).v & 0xFF
        return bytes([fill]) * n


class FillItem(Item):
    """``.fill repeat, size, value``."""

    __slots__ = ("repeat_expr", "unit", "value_expr")

    def __init__(self, line: int, repeat_expr: str, unit: int, value_expr: str):
        super().__init__(line)
        self.repeat_expr = repeat_expr
        self.unit = unit
        self.value_expr = value_expr

    def _repeat(self, env: Env, pc: int) -> int:
        n = _to_s32(_eval(env, pc, self.repeat_expr, self.line).v)
        if n < 0:
            raise AsmError(self.line, ".fill 的重复次数为负: %d" % n)
        return n

    def layout(self, env: Env, pc: int) -> int:
        return self._repeat(env, pc) * self.unit

    def encode(self, env: Env, pc: int) -> bytes:
        n = self._repeat(env, pc)
        mask = (1 << (self.unit * 8)) - 1
        val = _eval(env, pc, self.value_expr, self.line).v & mask
        return val.to_bytes(self.unit, "little") * n


class AlignItem(Item):
    """``.align N`` / ``.p2align N`` / ``.balign N``.

    In RISC-V gas ``.align N`` aligns to 2^N bytes.  Executable sections are
    padded with 4-byte nops (``13 00 00 00``, as gas does), others with zeros.
    """

    __slots__ = ("align", "directive")

    def __init__(self, line: int, align: int, directive: str):
        super().__init__(line)
        self.align = max(1, align)
        self.directive = directive

    def pad(self, offset: int) -> int:
        rem = offset % self.align
        return 0 if rem == 0 else self.align - rem

    def layout(self, env: Env, pc: int) -> int:
        return self.pad(pc)

    def encode(self, env: Env, pc: int) -> bytes:
        return b""


# ---------------------------------------------------------------------------
# 8. section model
# ---------------------------------------------------------------------------

class Section:
    """A section: attributes, item list and layout result."""

    __slots__ = ("name", "flags", "nobits", "items", "align", "addr", "size",
                 "order", "data", "has_code")

    def __init__(self, name: str, flags: str, nobits: bool, order: int):
        self.name = name
        self.flags = flags.lower()
        self.nobits = nobits
        self.items: List[Item] = []
        self.align = 1
        self.addr = 0
        self.size = 0
        self.order = order
        self.data = b""
        self.has_code = False

    @property
    def is_alloc(self) -> bool:
        return "a" in self.flags

    @property
    def is_exec(self) -> bool:
        return "x" in self.flags

    @property
    def is_write(self) -> bool:
        return "w" in self.flags

    def category(self) -> int:
        """0=code 1=rodata 2=data 3=bss 4=not in image."""
        if not self.is_alloc:
            return 4
        if self.nobits:
            return 3
        if self.is_exec:
            return 0
        if self.is_write:
            return 2
        return 1

    def note_align(self, a: int) -> None:
        if a > self.align:
            self.align = a


#: Common section name -> (flags, nobits), for shorthand directives such as
#: ``.text`` / ``.data`` / ``.bss`` / ``.rodata`` given without flags.
_KNOWN_SECTIONS: Dict[str, Tuple[str, bool]] = {
    ".text": ("ax", False),
    ".data": ("aw", False),
    ".bss": ("aw", True),
    ".rodata": ("a", False),
    ".srodata": ("a", False),
    ".sdata": ("aw", False),
    ".sbss": ("aw", True),
    ".init": ("ax", False),
    ".fini": ("ax", False),
}

#: Section name ordering priority within a category (matches the wildcard
#: order of the equivalent linker script).  Real ``ld`` collects all ``.bss``
#: before ``.sbss`` regardless of source order; sorting by first appearance
#: would shift addresses and change the ``%lo(sym)`` immediates.
_SECTION_NAME_ORDER: Dict[int, Tuple[str, ...]] = {
    0: (".text", ".init", ".fini"),          # code
    1: (".rodata", ".srodata"),              # read-only data
    2: (".data", ".sdata"),                  # writable data
    3: (".bss", ".sbss"),                    # zero-initialized
}


def _section_name_rank(name: str, category: int) -> int:
    """Return the sort priority of a section within its category (lower first).

    ``.bss`` -> 0, ``.sbss`` -> 1, ``.bss.foo`` -> 0, unknown name -> 0.
    """
    order = _SECTION_NAME_ORDER.get(category, ())
    for i, pref in enumerate(order):
        if name == pref or name.startswith(pref + "."):
            return i
    return 0


def _section_props(name: str, flags: Optional[str],
                   stype: Optional[str]) -> Tuple[str, bool]:
    """Normalize section attributes, returning ``(flags, nobits)``."""
    if flags is None and stype is None:
        if name in _KNOWN_SECTIONS:
            return _KNOWN_SECTIONS[name]
        for pref, props in _KNOWN_SECTIONS.items():
            if name.startswith(pref + "."):
                return props
        return ("", False)
    # keep only a/w/x, the flags that affect layout (MS etc. are merge semantics)
    keep = "".join(c for c in (flags or "").lower() if c in "awx")
    nobits = (stype or "").lower() in ("@nobits", "nobits", "%nobits")
    if "x" in keep:
        nobits = False
    if name in _KNOWN_SECTIONS and not keep:
        return _KNOWN_SECTIONS[name]
    return (keep, nobits)


# ---------------------------------------------------------------------------
# 9. parser
# ---------------------------------------------------------------------------

_LABEL_COLON_RE = re.compile(r"^([A-Za-z_.$][A-Za-z0-9_.$]*|\d+)\s*:\s*(.*)$", re.S)
#: Directive regex.  ``.2byte`` / ``.4byte`` / ``.8byte`` start with a digit,
#: so the first character class must allow digits.
_DIRECTIVE_RE = re.compile(r"^\.([A-Za-z0-9][A-Za-z0-9_.]*)\s*(.*)$", re.S)


class Parser:
    """Parse .s text into a ``section -> item list`` model.

    Tracks the current section (``cur``), the previous section (``prev``) and
    a section stack for ``.pushsection`` / ``.popsection``, plus symbol
    metadata (type, size, global/local, section) while turning each statement
    into :class:`Item` objects.  Sections keep their first-appearance order in
    ``section_order``.
    """

    def __init__(self, text: str, filename: str = "<string>"):
        self.text = text
        self.filename = filename
        self.sections: Dict[str, Section] = {}
        self.section_order: List[str] = []
        self.cur: Optional[Section] = None
        self.prev: Optional[str] = None
        self.section_stack: List[str] = []
        # symbol metadata
        self.sym_type: Dict[str, str] = {}
        self.sym_size: Dict[str, str] = {}
        self.sym_global: set = set()
        self.sym_local: set = set()
        self.sym_section: Dict[str, str] = {}
        self.warnings: List[str] = []

    # --- section management ---
    def get_section(self, name: str, flags: Optional[str] = None,
                    stype: Optional[str] = None) -> Section:
        sec = self.sections.get(name)
        if sec is None:
            f, nobits = _section_props(name, flags, stype)
            sec = Section(name, f, nobits, len(self.section_order))
            self.sections[name] = sec
            self.section_order.append(name)
        elif flags is not None or stype is not None:
            f, nobits = _section_props(name, flags, stype)
            if f or name in _KNOWN_SECTIONS:
                sec.flags = f
            sec.nobits = nobits
        return sec

    def switch(self, name: str, flags: Optional[str] = None,
               stype: Optional[str] = None) -> None:
        if self.cur is not None:
            self.prev = self.cur.name
        self.cur = self.get_section(name, flags, stype)

    # --- main flow ---
    def parse(self) -> None:
        for lineno, raw in enumerate(self.text.splitlines(), start=1):
            code = _strip_comment(raw)
            if not code.strip():
                continue
            for stmt in _split_statements(code):
                stmt = stmt.strip()
                if stmt:
                    self.parse_statement(stmt, lineno)

    def parse_statement(self, stmt: str, lineno: int) -> None:
        # 1) strip any number of leading labels
        while True:
            m = _LABEL_COLON_RE.match(stmt)
            if not m:
                break
            name = m.group(1)
            stmt = m.group(2).strip()
            sec = self._need_section(lineno)
            if name.isdigit():
                sec.items.append(LabelItem(lineno, None, int(name)))
            else:
                sec.items.append(LabelItem(lineno, name))
                self.sym_section.setdefault(name, sec.name)
            if not stmt:
                return
        if not stmt:
            return
        # 2) directive or instruction
        m = _DIRECTIVE_RE.match(stmt)
        if m:
            self.parse_directive(m.group(1).lower(), m.group(2).strip(), lineno)
            return
        self.parse_instruction(stmt, lineno)

    def _need_section(self, lineno: int) -> Section:
        if self.cur is None:
            self.switch(".text", "ax", "@progbits")
        assert self.cur is not None
        return self.cur

    # --- instructions ---
    def parse_instruction(self, stmt: str, lineno: int) -> None:
        sec = self._need_section(lineno)
        parts = stmt.split(None, 1)
        mnem = parts[0].lower()
        ops_text = parts[1].strip() if len(parts) > 1 else ""
        ops = _split_operands(ops_text, lineno) if ops_text else []
        if mnem not in _ENCODERS:
            hint = _UNSUPPORTED_MNEMONICS.get(mnem)
            if hint:
                raise AsmError(lineno, "不支持的指令 %r：%s" % (mnem, hint))
            raise AsmError(lineno, "未知指令: %r（rvasm 不会静默忽略未知指令；"
                                   "若是新语法请改用受支持的写法）" % mnem)
        if sec.is_alloc and not sec.is_exec:
            raise AsmError(lineno, "在非可执行节区 %s 中出现指令 `%s`，"
                                   "这通常意味着输入文件有误" % (sec.name, stmt))
        sec.has_code = True
        sec.note_align(4)
        sec.items.append(InstrItem(lineno, mnem, ops, stmt))

    # --- directives ---
    def parse_directive(self, name: str, args: str, lineno: int) -> None:
        sec = self._need_section(lineno)
        handler = _DIRECTIVE_HANDLERS.get(name)
        if handler is None:
            if name in _IGNORED_DIRECTIVES:
                return
            raise AsmError(lineno, "不支持的伪操作: .%s" % name)
        handler(self, sec, args, lineno)


#: Directives that can be safely ignored (they do not affect the image).
_IGNORED_DIRECTIVES = {
    "file", "ident", "option", "attribute", "loc", "gnu_attribute",
    "subsection", "end", "expand", "eject", "list", "title", "sbttl",
    "code_model", "arch", "scl", "stab", "stabn", "stabs", "line",
    # CFI debug info (no stack unwinding here, safe to ignore)
    "cfi_startproc", "cfi_endproc", "cfi_def_cfa_offset", "cfi_offset",
    "cfi_restore", "cfi_def_cfa", "cfi_remember_state",
    "cfi_restore_state", "cfi_personality", "cfi_lsda", "cfi_sections",
    "cfi_escape", "cfi_signal_frame", "cfi_return_column",
    "cfi_def_cfa_register", "cfi_adjust_cfa_offset", "cfi_undefined",
    "cfi_same_value", "cfi_val_offset", "cfi_val_encoded_addr",
    "cfi_window_save", "cfi_rel_offset", "cfi_register",
}


# ---- directive implementations ----

def _d_section(p: Parser, sec: Section, args: str, lineno: int) -> None:
    if not args:
        raise AsmError(lineno, ".section 缺少节区名")
    ops = _split_operands(args, lineno)
    name = ops[0].strip().strip('"')
    flags: Optional[str] = None
    stype: Optional[str] = None
    for o in ops[1:]:
        o = o.strip()
        if o.startswith('"'):
            flags = o.strip('"')
        elif o.startswith("@") or o.startswith("%"):
            stype = o.lower()
    p.switch(name, flags, stype)


def _d_rodata(p: Parser, sec: Section, args: str, lineno: int) -> None:
    p.switch(".rodata", "a", "@progbits")


def _d_pushsection(p: Parser, sec: Section, args: str, lineno: int) -> None:
    p.section_stack.append(p.cur.name if p.cur else ".text")
    _d_section(p, sec, args, lineno)


def _d_popsection(p: Parser, sec: Section, args: str, lineno: int) -> None:
    if not p.section_stack:
        raise AsmError(lineno, ".popsection 与 .pushsection 不配对")
    p.switch(p.section_stack.pop())


def _d_previous(p: Parser, sec: Section, args: str, lineno: int) -> None:
    if p.prev is None:
        raise AsmError(lineno, ".previous 之前没有任何节区切换")
    p.switch(p.prev)


def _d_globl(p: Parser, sec: Section, args: str, lineno: int) -> None:
    for nm in _split_operands(args, lineno):
        nm = nm.strip()
        if nm:
            p.sym_global.add(nm)
            p.sym_local.discard(nm)


def _d_local(p: Parser, sec: Section, args: str, lineno: int) -> None:
    for nm in _split_operands(args, lineno):
        nm = nm.strip()
        if nm:
            p.sym_local.add(nm)
            p.sym_global.discard(nm)


def _d_extern(p: Parser, sec: Section, args: str, lineno: int) -> None:
    return


def _d_type(p: Parser, sec: Section, args: str, lineno: int) -> None:
    ops = _split_operands(args, lineno)
    if len(ops) < 2:
        raise AsmError(lineno, ".type 需要 `名字, 类型` 两个参数")
    nm = ops[0].strip()
    typ = ops[1].strip().lstrip("@%").lower()
    if typ in ("function", "func"):
        p.sym_type[nm] = "func"
    elif typ in ("object", "obj"):
        p.sym_type[nm] = "object"
    else:
        p.sym_type[nm] = "notype"


def _d_size(p: Parser, sec: Section, args: str, lineno: int) -> None:
    ops = _split_operands(args, lineno)
    if len(ops) < 2:
        raise AsmError(lineno, ".size 需要 `名字, 表达式` 两个参数")
    nm = ops[0].strip()
    expr = ", ".join(ops[1:])
    p.sym_size[nm] = expr
    sec.items.append(SizeItem(lineno, nm, expr))


def _d_align_common(p: Parser, sec: Section, args: str, lineno: int,
                    pow2: bool, name: str) -> None:
    ops = _split_operands(args, lineno)
    if not ops:
        raise AsmError(lineno, ".%s 缺少参数" % name)
    n = _to_s32(_eval(Env(), 0, ops[0], lineno).v)
    if n < 0:
        raise AsmError(lineno, ".%s 的对齐参数为负: %d" % (name, n))
    align = (1 << n) if pow2 else max(1, n)
    if align > (1 << 20):
        raise AsmError(lineno, ".%s 的对齐值过大: %d" % (name, align))
    sec.note_align(align)
    sec.items.append(AlignItem(lineno, align, "." + name))


def _d_align(p: Parser, sec: Section, args: str, lineno: int) -> None:
    # RISC-V gas: .align N is equivalent to .p2align N (2^N bytes)
    _d_align_common(p, sec, args, lineno, True, "align")


def _d_balign(p: Parser, sec: Section, args: str, lineno: int) -> None:
    _d_align_common(p, sec, args, lineno, False, "balign")


def _d_p2align(p: Parser, sec: Section, args: str, lineno: int) -> None:
    _d_align_common(p, sec, args, lineno, True, "p2align")


def _mk_data(unit: int, directive: str) -> Callable:
    def handler(p: Parser, sec: Section, args: str, lineno: int) -> None:
        if not args.strip():
            raise AsmError(lineno, ".%s 缺少数值" % directive)
        exprs = _split_operands(args, lineno)
        sec.items.append(DataItem(lineno, unit, exprs, "." + directive))
    return handler


def _mk_float(fmt: str, directive: str) -> Callable:
    def handler(p: Parser, sec: Section, args: str, lineno: int) -> None:
        if not args.strip():
            raise AsmError(lineno, ".%s 缺少数值" % directive)
        exprs = _split_operands(args, lineno)
        sec.items.append(FloatItem(lineno, fmt, exprs, "." + directive))
    return handler


def _d_string(p: Parser, sec: Section, args: str, lineno: int, nul: bool,
              name: str) -> None:
    out = bytearray()
    i = 0
    n = len(args)
    found = False
    while i < n:
        c = args[i]
        if c in " \t,":
            i += 1
            continue
        if c != '"':
            raise AsmError(lineno, ".%s 的参数必须是带引号的字符串: %r"
                           % (name, args))
        j = i + 1
        buf: List[str] = []
        while j < n:
            if args[j] == "\\" and j + 1 < n:
                buf.append(args[j])
                buf.append(args[j + 1])
                j += 2
                continue
            if args[j] == '"':
                break
            buf.append(args[j])
            j += 1
        if j >= n:
            raise AsmError(lineno, ".%s 的字符串缺少结尾引号" % name)
        out.extend(_unescape_string("".join(buf), lineno))
        if nul:
            out.append(0)
        found = True
        i = j + 1
    if not found:
        raise AsmError(lineno, ".%s 缺少字符串" % name)
    sec.items.append(StrItem(lineno, bytes(out)))


def _d_base64(p: Parser, sec: Section, args: str, lineno: int) -> None:
    import base64
    try:
        data = bytearray()
        for part in args.split(','):
            part = part.strip()
            if len(part) < 2 or part[0] != '"' or part[-1] != '"':
                raise ValueError
            data.extend(base64.b64decode(part[1:-1], validate=True))
    except ValueError as exc:
        raise AsmError(lineno, '.base64 格式错误') from exc
    sec.items.append(StrItem(lineno, bytes(data)))


def _d_string_nul(p: Parser, sec: Section, args: str, lineno: int) -> None:
    _d_string(p, sec, args, lineno, True, "string")


def _d_asciz(p: Parser, sec: Section, args: str, lineno: int) -> None:
    _d_string(p, sec, args, lineno, True, "asciz")


def _d_ascii(p: Parser, sec: Section, args: str, lineno: int) -> None:
    _d_string(p, sec, args, lineno, False, "ascii")


def _d_zero(p: Parser, sec: Section, args: str, lineno: int) -> None:
    ops = _split_operands(args, lineno)
    if not ops:
        raise AsmError(lineno, ".zero 缺少长度")
    sec.items.append(SpaceItem(lineno, ops[0], None, ".zero"))


def _d_space(p: Parser, sec: Section, args: str, lineno: int) -> None:
    ops = _split_operands(args, lineno)
    if not ops:
        raise AsmError(lineno, ".space 缺少长度")
    sec.items.append(SpaceItem(lineno, ops[0],
                               ops[1] if len(ops) > 1 else None, ".space"))


def _d_fill(p: Parser, sec: Section, args: str, lineno: int) -> None:
    ops = _split_operands(args, lineno)
    if not ops:
        raise AsmError(lineno, ".fill 缺少参数")
    if len(ops) == 1:
        sec.items.append(SpaceItem(lineno, ops[0], None, ".fill"))
        return
    unit = _to_s32(_eval(Env(), 0, ops[1], lineno).v)
    if unit not in (1, 2, 4, 8):
        raise AsmError(lineno, ".fill 的 size 必须是 1/2/4/8，实际是 %d" % unit)
    sec.items.append(FillItem(lineno, ops[0], unit,
                              ops[2] if len(ops) > 2 else "0"))


def _d_set(p: Parser, sec: Section, args: str, lineno: int) -> None:
    ops = _split_operands(args, lineno)
    if len(ops) < 2:
        raise AsmError(lineno, ".set 需要 `名字, 表达式` 两个参数")
    nm = ops[0].strip()
    p.sym_section.setdefault(nm, sec.name)
    sec.items.append(SetItem(lineno, nm, ", ".join(ops[1:])))


def _d_comm(p: Parser, sec: Section, args: str, lineno: int) -> None:
    """.comm name, length[, alignment]: allocate in .bss."""
    ops = _split_operands(args, lineno)
    if len(ops) < 2:
        raise AsmError(lineno, ".comm 需要 `名字, 长度[, 对齐]` 参数")
    nm = ops[0].strip()
    length = ops[1].strip()
    bss = p.get_section(".bss", "aw", "@nobits")
    if len(ops) > 2:
        align = max(1, _to_s32(_eval(Env(), 0, ops[2], lineno).v))
        bss.items.append(AlignItem(lineno, align, ".balign"))
        bss.note_align(align)
    bss.items.append(LabelItem(lineno, nm))
    bss.items.append(SpaceItem(lineno, length, None, ".comm"))
    p.sym_type.setdefault(nm, "object")
    p.sym_size.setdefault(nm, length)
    p.sym_global.add(nm)
    p.sym_section[nm] = ".bss"


def _mk_section_switch(base: str, flags: str, stype: str) -> Callable:
    """Build the handler for shorthand directives like ``.text`` / ``.data`` / ``.bss``.

    With an argument (e.g. ``.text 1``) the subsection name becomes ``.text.1``.
    """
    def handler(p: Parser, sec: Section, args: str, lineno: int) -> None:
        name = base
        a = args.strip()
        if a:
            sub = _split_operands(a, lineno)[0].strip()
            if sub and sub != "0":
                if not sub.isdigit():
                    raise AsmError(lineno, ".%s 的子节区参数应为数字: %r"
                                   % (base.lstrip("."), sub))
                name = base + "." + sub
        p.switch(name, flags, stype)
    return handler


_DIRECTIVE_HANDLERS: Dict[str, Callable[[Parser, Section, str, int], None]] = {
    "section": _d_section,
    "pushsection": _d_pushsection,
    "popsection": _d_popsection,
    "previous": _d_previous,
    "globl": _d_globl,
    "global": _d_globl,
    "local": _d_local,
    "weak": _d_globl,
    "extern": _d_extern,
    "type": _d_type,
    "size": _d_size,
    "align": _d_align,
    "balign": _d_balign,
    "p2align": _d_p2align,
    "byte": _mk_data(1, "byte"),
    "half": _mk_data(2, "half"),
    "short": _mk_data(2, "short"),
    "word": _mk_data(4, "word"),
    "long": _mk_data(4, "long"),
    "int": _mk_data(4, "int"),
    "2byte": _mk_data(2, "2byte"),
    "4byte": _mk_data(4, "4byte"),
    "8byte": _mk_data(8, "8byte"),
    "quad": _mk_data(8, "quad"),
    "dword": _mk_data(8, "dword"),
    "float": _mk_float("f", "float"),
    "double": _mk_float("d", "double"),
    "zero": _d_zero,
    "space": _d_space,
    "skip": _d_space,
    "fill": _d_fill,
    "base64": _d_base64,
    "string": _d_string_nul,
    "asciz": _d_asciz,
    "ascii": _d_ascii,
    "set": _d_set,
    "equ": _d_set,
    "equiv": _d_set,
    "comm": _d_comm,
    "lcomm": _d_comm,
    "rodata": _d_rodata,
}
_DIRECTIVE_HANDLERS["text"] = _mk_section_switch(".text", "ax", "@progbits")
_DIRECTIVE_HANDLERS["data"] = _mk_section_switch(".data", "aw", "@progbits")
_DIRECTIVE_HANDLERS["bss"] = _mk_section_switch(".bss", "aw", "@nobits")


# ---------------------------------------------------------------------------
# 10. assembler: layout -> emit -> output
# ---------------------------------------------------------------------------

class AssembleResult:
    """Assembly and link result.

    Fields: ``image`` (flat binary), ``base``, ``sections`` (address/size/
    flags/nobits per section), ``symbols``, ``instructions`` (address ->
    source line/text/size for the heatmap), ``entry`` / ``entry_addr``,
    ``image_size`` (file bytes), ``mem_size`` (address space including .bss),
    ``warnings`` and ``symbol_json`` (the JSON-serializable symbol table).
    """

    def __init__(self) -> None:
        self.image: bytes = b""
        self.base: int = 0
        self.sections: List[Dict[str, Any]] = []
        self.symbols: Dict[str, Dict[str, Any]] = {}
        self.instructions: List[Dict[str, Any]] = []
        self.entry: Optional[str] = None
        self.entry_addr: Optional[int] = None
        self.image_size: int = 0
        self.mem_size: int = 0
        self.warnings: List[str] = []
        self.symbol_json: Dict[str, Any] = {}

    def to_json(self) -> Dict[str, Any]:
        return {
            "symbols": self.symbols,
            "sections": {s["name"]: {"addr": s["addr"], "size": s["size"],
                                     "flags": s["flags"], "nobits": s["nobits"]}
                         for s in self.sections},
            "entry": self.entry,
            "image_size": self.image_size,
            "base": self.base,
            "mem_size": self.mem_size,
            "instructions": self.instructions,
        }


class Assembler:
    """Three-phase RV32I assembler: parse -> iterative layout -> emit.

    ``run()`` parses the source with :class:`Parser`, iterates layout until
    symbol addresses and item sizes stabilize (at most ``MAX_LAYOUT_PASSES``
    passes), emits the flat image, then builds the symbol table and instruction
    list.  Section layout follows ``_sorted_sections()``.
    """

    MAX_LAYOUT_PASSES = 24

    def __init__(self, text: str, filename: str = "<string>", base: int = 0):
        self.filename = filename
        self.base = base
        self.parser = Parser(text, filename)
        self.warnings: List[str] = []
        self.sections: List[Section] = []
        self.sym_addrs: Dict[str, int] = {}
        self.local_defs: Dict[int, List[Tuple[int, int]]] = {}
        self.size_pcs: Dict[str, int] = {}
        self.symbols_out: Dict[str, Dict[str, Any]] = {}
        self.mem_size = 0
        self.image = b""

    # ---------- section ordering ----------
    def _sorted_sections(self) -> List[Section]:
        """Order sections by category (code, rodata, data, bss), then by name
        priority, then by first-appearance order.

        Name priority matters: real ld collects sections with wildcards such as
        ``.bss : { *(.bss .bss.* .sbss .sbss.*) }``, so ``.bss`` always precedes
        ``.sbss`` in the same input file regardless of source order.
        """
        alloc = [s for s in self.sections if s.category() != 4]

        def key(s: Section) -> Tuple[int, int, int]:
            cat = s.category()
            return (cat, _section_name_rank(s.name, cat), s.order)

        alloc.sort(key=key)
        return alloc

    # ---------- layout ----------
    def _layout_once(self, symtab: Dict[str, int],
                     local_defs: Dict[int, List[Tuple[int, int]]]
                     ) -> Tuple[Dict[str, int], Dict[int, List[Tuple[int, int]]],
                                Dict[str, int], int]:
        env = Env(symtab, local_defs, allow_undef=True, warnings=self.warnings)
        ordered = self._sorted_sections()
        addr = self.base
        new_syms: Dict[str, int] = {}
        new_locals: Dict[int, List[Tuple[int, int]]] = {}
        size_pcs: Dict[str, int] = {}
        set_pending: List[Tuple[SetItem, int]] = []
        seq = 0
        for sec in ordered:
            if sec.has_code and sec.align < 4:
                sec.align = 4
            rem = addr % sec.align
            if rem:
                addr += sec.align - rem
            sec.addr = addr
            off = 0
            for item in sec.items:
                pc = addr + off
                env.seq = seq
                if isinstance(item, LabelItem):
                    if item.numeric is not None:
                        new_locals.setdefault(item.numeric, []).append((seq, pc))
                    elif item.name is not None:
                        if item.name in new_syms:
                            env.warn(item.line, "符号 %s 重复定义，保留第一次的地址"
                                     % item.name)
                        else:
                            new_syms[item.name] = pc
                    item.size = 0
                elif isinstance(item, SetItem):
                    item.size = 0
                    set_pending.append((item, pc))
                elif isinstance(item, SizeItem):
                    item.size = 0
                    size_pcs[item.name] = pc
                elif isinstance(item, MetaItem):
                    item.size = 0
                else:
                    n = item.layout(env, pc)
                    item.size = n
                    off += n
                seq += 1
            # Executable sections: gas rounds the section size up to the
            # section's own alignment, which shifts following sections.
            # Data sections are not rounded (gas does not either).
            # GCC output is a multiple of 4 bytes with alignment <= 4, so this
            # tail is always 0 for compiler-generated input.
            tail = 0
            if sec.is_exec and sec.align > 1:
                rem = off % sec.align
                if rem:
                    tail = sec.align - rem
            sec.size = off + tail
            addr += sec.size
        for it, pc in set_pending:
            env.seq = 0
            try:
                new_syms[it.name] = it.value(env, pc)
            except AsmError:
                new_syms.setdefault(it.name, 0)
        return new_syms, new_locals, size_pcs, addr - self.base

    def layout(self) -> None:
        symtab: Dict[str, int] = {}
        local_defs: Dict[int, List[Tuple[int, int]]] = {}
        for _ in range(self.MAX_LAYOUT_PASSES):
            new_syms, new_locals, size_pcs, mem_size = self._layout_once(
                symtab, local_defs)
            stable = (new_syms == symtab and new_locals == local_defs)
            symtab, local_defs = new_syms, new_locals
            self.size_pcs = size_pcs
            self.mem_size = mem_size
            if stable:
                break
        else:
            raise AsmError(None, "布局迭代 %d 轮仍未收敛（伪指令长度不断变化），"
                                 "请检查是否有循环依赖的符号定义"
                           % self.MAX_LAYOUT_PASSES)
        self.sym_addrs = symtab
        self.local_defs = local_defs

    # ---------- %pcrel_lo pairing table ----------
    def _build_pcrel_map(self) -> Dict[int, str]:
        """Scan ``auipc rd, %pcrel_hi(sym)`` and map auipc address -> target symbol."""
        out: Dict[int, str] = {}
        for sec in self._sorted_sections():
            off = 0
            for item in sec.items:
                pc = sec.addr + off
                if isinstance(item, InstrItem) and item.mnem in ("auipc", "lui") \
                        and len(item.ops) == 2 and item.ops[1].strip().startswith("%"):
                    try:
                        mod, inner = _split_reloc(item.ops[1], item.line)
                    except AsmError:
                        mod, inner = "", ""
                    if mod == "%pcrel_hi":
                        toks = _tokenize_expr(inner, item.line)
                        if len(toks) == 1 and toks[0][0] == "sym":
                            out[pc] = toks[0][1]
                off += item.size
        return out

    # ---------- emission ----------
    #: 4-byte nop: ``addi x0, x0, 0``
    NOP4 = _w(_enc_i(0x13, 0, 0, 0, 0))
    #: 2-byte nop: ``c.nop`` (gas uses it for padding even with -march=rv32i)
    NOP2 = b"\x01\x00"
    #: 1-byte padding
    NOP1 = b"\x00"

    def _fill_gap(self, pad: int, off: int, sec: Section) -> bytes:
        """Generate alignment padding bytes (shared by ``.align`` and section tails).

        Matches GNU as: non-executable sections are zero-filled; executable
        sections are filled from the smallest unit up: one-byte nop (``00``),
        two-byte ``c.nop`` (``01 00``), then four-byte ``addi x0, x0, 0``
        (``13 00 00 00``), so a 7-byte gap is ``00`` + ``01 00`` + 4-byte nop.
        GCC functions are 4-byte multiples, so only 4-byte nops appear in
        practice; 1/2-byte padding only occurs in hand-written assembly.
        """
        if pad <= 0:
            return b""
        if not sec.is_exec:
            return b"\x00" * pad
        out = bytearray()
        remain = pad
        # 1) one byte first to make the offset even
        if remain % 2 == 1:
            out += self.NOP1
            remain -= 1
        # 2) then 2-byte nops to reach a multiple of 4
        while remain % 4 != 0:
            out += self.NOP2
            remain -= 2
        # 3) the rest uses 4-byte nops
        while remain > 0:
            out += self.NOP4
            remain -= 4
        return bytes(out)

    def _pad_bytes(self, off: int, item: AlignItem, sec: Section) -> bytes:
        """Padding produced by an ``.align`` item."""
        return self._fill_gap(item.pad(off), off, sec)

    def emit(self) -> None:
        pcrel_map = self._build_pcrel_map()
        env = Env(self.sym_addrs, self.local_defs, allow_undef=False,
                  pcrel_map=pcrel_map, warnings=self.warnings)
        body = bytearray(self.mem_size)
        last_progbits_end = 0
        seq = 0
        for sec in self._sorted_sections():
            off = 0
            chunks: List[bytes] = []
            for item in sec.items:
                pc = sec.addr + off
                env.seq = seq
                if isinstance(item, (LabelItem, SetItem, SizeItem, MetaItem)):
                    pass
                elif isinstance(item, AlignItem):
                    chunks.append(self._pad_bytes(off, item, sec))
                else:
                    data = item.encode(env, pc)
                    if len(data) != item.size:
                        raise AsmError(item.line,
                                       "内部错误：条目长度 %d 与布局长度 %d 不一致"
                                       % (len(data), item.size))
                    chunks.append(data)
                off += item.size
                seq += 1
            # executable section tail: pad up to the section's own alignment (as gas)
            if sec.size > off:
                chunks.append(self._fill_gap(sec.size - off, off, sec))
            sec.data = b"".join(chunks)
            if len(sec.data) != sec.size:
                raise AsmError(None, "内部错误：节区 %s 实际长度 %d 与布局 %d 不一致"
                               % (sec.name, len(sec.data), sec.size))
            if not sec.nobits and sec.data:
                start = sec.addr - self.base
                body[start:start + len(sec.data)] = sec.data
                last_progbits_end = max(last_progbits_end,
                                        start + len(sec.data))
        # .bss occupies address space only: the image ends at the last PROGBITS section
        self.image = bytes(body[:last_progbits_end])

    # ---------- symbol table ----------
    def build_symbol_table(self) -> None:
        p = self.parser
        base_env = Env(self.sym_addrs, self.local_defs)
        out: Dict[str, Dict[str, Any]] = {}
        for name, addr in self.sym_addrs.items():
            sec_name = p.sym_section.get(name, "")
            if not sec_name:
                for s in self.sections:
                    if s.size and s.addr <= addr < s.addr + s.size:
                        sec_name = s.name
                        break
            typ = p.sym_type.get(name, "notype")
            size = 0
            if name in p.sym_size:
                pc_for_dot = self.size_pcs.get(name, addr)
                try:
                    size = _eval(base_env, pc_for_dot, p.sym_size[name]).v
                except AsmError:
                    size = 0
            ent: Dict[str, Any] = {
                "addr": addr, "size": size, "type": typ, "section": sec_name,
            }
            if name in p.sym_global and name not in p.sym_local:
                ent["global"] = True
            elif name.startswith((".L", ".LANCHOR", "CSWTCH", "$")):
                ent["local"] = True
            out[name] = ent
        self.symbols_out = dict(
            sorted(out.items(), key=lambda kv: (kv[1]["addr"], kv[0])))

    # ---------- entry point ----------
    def run(self, entry: Optional[str]) -> AssembleResult:
        self.parser.parse()
        self.sections = [self.parser.sections[n]
                         for n in self.parser.section_order]
        self.layout()
        self.emit()
        self.build_symbol_table()

        res = AssembleResult()
        res.image = self.image
        res.base = self.base
        res.image_size = len(self.image)
        res.mem_size = self.mem_size
        res.entry = entry
        res.entry_addr = self.sym_addrs.get(entry) if entry else None
        res.symbols = self.symbols_out
        res.sections = [
            {"name": s.name, "addr": s.addr, "size": s.size,
             "nobits": s.nobits, "flags": s.flags, "category": s.category()}
            for s in self._sorted_sections()
        ]
        # List of assembly instructions in executable sections
        # (address -> source line / text / size).
        # The code heatmap uses this to map generated BF ranges back to
        # individual assembly instructions.
        insns: List[Dict[str, Any]] = []
        for sec in self._sorted_sections():
            if not sec.is_exec:
                continue
            off = 0
            for item in sec.items:
                pc = sec.addr + off
                if isinstance(item, InstrItem):
                    insns.append({
                        "addr": pc,
                        "size": item.size,
                        "line": item.line,
                        "text": item.text,
                        "section": sec.name,
                    })
                off += item.size
        insns.sort(key=lambda x: (x["addr"], x["line"]))
        res.instructions = insns
        res.warnings = list(self.warnings)
        res.symbol_json = res.to_json()
        if entry and res.entry_addr is None:
            res.warnings.append("警告: 入口符号 %r 未在镜像中定义" % entry)
        return res


def assemble(text: str, filename: str = "<string>", base: int = 0,
             entry: Optional[str] = "main") -> AssembleResult:
    """Assemble one ``.s`` source text and return an :class:`AssembleResult`.

    Parameters:
      text     assembly source (GNU as syntax, as emitted by GCC).
      filename name used in error messages and diagnostics.
      base     base address of the flat image (default 0).
      entry    entry symbol name to resolve; ``None`` skips entry resolution.

    Side effects: none; all warnings and the symbol JSON are returned in the
    result object.  Raises :class:`AsmError` on syntax or layout errors.
    """
    return Assembler(text, filename, base).run(entry)


# ---------------------------------------------------------------------------
# 11. incremental assembly interface (reused by other components)
# ---------------------------------------------------------------------------

def assemble_one(text: str, pc: int,
                 symbols: Optional[Dict[str, Any]] = None,
                 labels: Optional[Dict[str, Any]] = None,
                 line: Optional[int] = None
                 ) -> Tuple[bytes, List[Dict[str, Any]]]:
    """Incrementally assemble **one** instruction / pseudo-instruction / data directive.

    Parameters
    ----------
    text    : one assembly statement (comments already stripped; a ``name:``
              prefix label is allowed).
    pc      : absolute address where this statement will be placed (needed by
              PC-relative pseudo-instructions and branches).
    symbols : known symbol table, ``{name: address}`` or
              ``{name: {"addr": address}}``.
    labels  : extra label table merged with symbols; labels win on conflicts.
    line    : source line number reported on errors.

    Returns
    -------
    ``(bytes, relocs)``:

    * ``bytes``  : encoded result (0/2/4/8/... bytes).
    * ``relocs`` : list of unresolved-symbol records, each shaped like::

          {"offset": 0, "size": 4, "kind": "pcrel_hi",
           "symbol": "foo", "addend": 0}

      ``offset`` is relative to the start of the bytes returned here.  The
      list is empty when everything resolved successfully.

    Notes
    -----
    * Unknown **symbols** do not raise: they are encoded as 0 and recorded in
      ``relocs`` so the caller can patch them later.
    * Unknown **instructions** still raise :class:`AsmError` (never silently
      ignored).
    * Numeric local labels such as ``1f`` / ``1b`` cannot be resolved across
      statements in single-statement mode; only labels inside the same
      statement are supported.  Use named labels across statements.
    """
    symtab: Dict[str, int] = {}

    def _absorb(table: Optional[Dict[str, Any]]) -> None:
        if not table:
            return
        for k, v in table.items():
            if isinstance(v, dict):
                if "addr" in v:
                    symtab[str(k)] = int(v["addr"])
            elif isinstance(v, (int, bool)):
                symtab[str(k)] = int(v)
            elif isinstance(v, str):
                try:
                    symtab[str(k)] = int(v, 0)
                except ValueError:
                    pass

    _absorb(symbols)
    _absorb(labels)

    cleaned = _strip_comment(text)
    stmts = _split_statements(cleaned)
    if not stmts:
        return b"", []

    parser = Parser("")
    parser.switch(".text", "ax", "@progbits")
    env = Env(symtab, {}, allow_undef=True, pcrel_map={}, warnings=[],
              collect_relocs=True)
    warnings: List[str] = []
    out = bytearray()
    for stmt in stmts:
        stmt = stmt.strip()
        if not stmt:
            continue
        assert parser.cur is not None
        parser.cur.items.clear()
        try:
            parser.parse_statement(stmt, line if line is not None else 1)
        except AsmError as e:
            if e.line is None:
                e.line = line
            raise
        off = len(out)
        cur_pc = pc + off
        for item in parser.cur.items:
            env.seq = 0
            if isinstance(item, LabelItem):
                if item.numeric is None and item.name:
                    symtab[item.name] = cur_pc
                    env.symtab[item.name] = cur_pc
                continue
            if isinstance(item, (SetItem, SizeItem, MetaItem)):
                if isinstance(item, SetItem):
                    try:
                        symtab[item.name] = item.value(env, cur_pc)
                        env.symtab[item.name] = symtab[item.name]
                    except AsmError:
                        pass
                continue
            if isinstance(item, AlignItem):
                pad = item.pad(off)
                out.extend(b"\x00" * pad)
                continue
            out.extend(item.encode(env, cur_pc))
    warnings.extend(env.warnings)
    return bytes(out), env.relocs


# ---------------------------------------------------------------------------
# 12. command line
# ---------------------------------------------------------------------------

def _parse_int(text: str) -> int:
    try:
        return int(text, 0)
    except ValueError:
        raise argparse.ArgumentTypeError("无法解析的整数: %r" % text)


def _print_summary(res: AssembleResult, out_path: Path,
                   sym_path: Optional[Path]) -> None:
    print("=== rvasm 汇编完成 ===")
    print("基址: 0x%08x" % res.base)
    print("节区布局:")
    for s in res.sections:
        kind = "NOBITS" if s.get("nobits") else "PROGBITS"
        print("  %-22s 地址=0x%08x 大小=%8d  [%s, flags=%s]"
              % (s["name"], s["addr"], s["size"], kind, s.get("flags") or "-"))
    bss_total = sum(s["size"] for s in res.sections if s.get("nobits"))
    if res.entry:
        if res.entry_addr is not None:
            print("入口: %s @ 0x%08x" % (res.entry, res.entry_addr))
        else:
            print("入口: %s（未定义）" % res.entry)
    print("符号数: %d" % len(res.symbols))
    print("镜像: %s  文件大小=%d 字节 (0x%x)"
          % (out_path, res.image_size, res.image_size))
    print("地址空间总需求: %d 字节 (0x%x)，其中 .bss 占 %d 字节（不写文件）"
          % (res.mem_size, res.mem_size, bss_total))
    if sym_path:
        print("符号表: %s" % sym_path)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="rvasm.py",
        description="RV32I 汇编器 + 链接器：把 GNU as 语法的 .s 变成"
                    "平坦二进制镜像与符号表 JSON")
    ap.add_argument("input", help="输入的 .s 文件（GCC 输出）")
    ap.add_argument("-o", "--output", required=True, help="输出的平坦二进制镜像")
    ap.add_argument("--sym", help="输出的符号表 JSON")
    ap.add_argument("--base", type=_parse_int, default=0,
                    help="镜像基址（默认 0x0）")
    ap.add_argument("--entry", default="main", help="入口符号名（默认 main）")
    ap.add_argument("-q", "--quiet", action="store_true", help="不打印摘要")
    args = ap.parse_args(argv)

    in_path = Path(args.input)
    try:
        text = in_path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        print("错误: 无法读取输入文件 %s: %s" % (in_path, e), file=sys.stderr)
        return 2

    if args.base % 4 != 0:
        print("警告: 基址 0x%x 不是 4 的倍数，.text 会自动对齐到 4 字节边界"
              % args.base, file=sys.stderr)

    try:
        res = assemble(text, str(in_path), base=args.base, entry=args.entry)
    except AsmError as e:
        print("%s: %s" % (in_path.name, e.format()), file=sys.stderr)
        return 1

    out_path = Path(args.output)
    try:
        if out_path.parent and str(out_path.parent):
            out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(res.image)
    except OSError as e:
        print("错误: 无法写入 %s: %s" % (out_path, e), file=sys.stderr)
        return 2

    sym_path = Path(args.sym) if args.sym else None
    if sym_path is not None:
        try:
            if sym_path.parent and str(sym_path.parent):
                sym_path.parent.mkdir(parents=True, exist_ok=True)
            sym_path.write_text(
                json.dumps(res.symbol_json, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8")
        except OSError as e:
            print("错误: 无法写入 %s: %s" % (sym_path, e), file=sys.stderr)
            return 2

    for w in res.warnings:
        print(w, file=sys.stderr)
    if not args.quiet:
        _print_summary(res, out_path, sym_path)
    return 0


if __name__ == "__main__":
    # Relax only encoding errors, not the encoding itself: a Chinese Windows
    # console can display Chinese via GBK, and redirected output keeps using
    # the system default encoding as well.
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(errors="replace")
        except Exception:
            pass
    sys.exit(main())
