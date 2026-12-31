#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stage1/ref_s1.py — Python reference interpreter for stage1 (three-tape 32-bit BF + word-level extensions).

Purpose: **differential-testing baseline**. `s1_to_bf.py` translates stage1 programs
into stage0 standard BF; whether the translation is correct is decided by byte-for-byte
comparison of output and tape state between this interpreter and the stage0 interpreter.

Implemented strictly according to `stage1/SPEC.md`. Wherever this differs from the
SPEC, the SPEC is authoritative and this file is fixed.

Usage:
    python stage1/ref_s1.py prog.s1 [--input FILE] [--limit N]
                                    [--dump TAPE:LO:HI] [--trace]

As a module:
    from ref_s1 import run
    r = run(source, input_bytes=b"")   # -> Result(out, steps, tapes, ptrs)
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
import re

MASK32 = 0xFFFFFFFF

# Operators with a "#immediate" or "@absolute index" suffix (§2 §4)
_IMM_OPS = set("kabAOXMDEGHILJ")
# Instructions that support operand forms (binary operations + transfers)
_OPERAND_OPS = _IMM_OPS | set("qr&|^*duestcwxfF")
# Operators with a "=byte index" suffix (§5)
_LANE_OPS = set("pP")
# Operators for plain single-tape instructions (§1.1 §3)
_PLAIN_OPS = set("+-<>[]{}.,qr&|^*duest~ghinzcwx")
_WORD_DATA = re.compile(r"Y([123])@([0-9]+):([0-9a-fA-F]+)")


class S1Error(Exception):
    pass


@dataclass
class Ins:
    op: str
    tape: int            # 0,1,2
    arg: object = None   # immediate / byte index / absolute index
    form: str = "adj"    # "adj" adjacent | "imm" immediate | "abs" absolute index
    pos: int = 0         # line number
    match: int = -1      # [ ] pairing


def _read_literal(src: str, i: int, line: int) -> tuple[int, int]:
    """Read the literal after `#`: decimal (default), 0x hex, or 0b binary.

    Returns (value, new index). Truncation or range checks for hex and binary values
    are handled by the caller.
    """
    n = len(src)
    if i + 1 < n and src[i] == "0" and src[i + 1] in "xX":
        j = i + 2
        while j < n and src[j] in "0123456789abcdefABCDEF":
            j += 1
        if j == i + 2:
            raise S1Error(f"第 {line} 行：0x 后缺少十六进制数字")
        return int(src[i + 2:j], 16), j
    if i + 1 < n and src[i] == "0" and src[i + 1] in "bB":
        j = i + 2
        while j < n and src[j] in "01":
            j += 1
        if j == i + 2:
            raise S1Error(f"第 {line} 行：0b 后缺少二进制数字")
        return int(src[i + 2:j], 2), j
    j = i
    while j < n and src[j].isdigit():
        j += 1
    if j == i:
        raise S1Error(f"第 {line} 行：# 后缺少字面量（十进制，或 0x/0b 前缀）")
    v = int(src[i:j], 10)
    if v > MASK32:
        raise S1Error(f"第 {line} 行：立即数 {v} 超过 32 位")
    return v, j


def parse(src: str) -> list[Ins]:
    ins: list[Ins] = []
    i, n = 0, len(src)
    line = 1
    while i < n:
        ch = src[i]
        if ch == "\n":
            line += 1; i += 1; continue
        if ch == "#":                       # line comment
            while i < n and src[i] != "\n":
                i += 1
            continue
        if ch in " \t\r":
            i += 1; continue
        if ch == "Y":
            data = _WORD_DATA.match(src, i)
            if data is None or len(data[3]) % 8:
                raise S1Error(f"第 {line} 行：无效的字数据段")
            ins.append(Ins(ch, int(data[1]) - 1, (int(data[2]), bytes.fromhex(data[3])),
                           "data", line))
            i = data.end()
            continue
        if ch not in _PLAIN_OPS and ch not in _OPERAND_OPS and ch not in _LANE_OPS:
            raise S1Error(f"第 {line} 行：未定义字符 {ch!r}")
        i += 1
        if i >= n or src[i] not in "123":
            raise S1Error(f"第 {line} 行：{ch!r} 后缺少磁带号 1/2/3")
        tape = int(src[i]) - 1
        i += 1

        if ch in "><" and i + 1 < n and src[i] == "#" and src[i + 1].isdigit():
            count, i = _read_literal(src, i + 1, line)
            if count > MASK32:
                raise S1Error(f"第 {line} 行：移动格数超过 32 位")
            ins.append(Ins(ch, tape, count, "imm", line))
        elif ch in _LANE_OPS:               # pN=j / PN=j
            if i >= n or src[i] != "=":
                raise S1Error(f"第 {line} 行：{ch}{tape+1} 后应为 '='")
            i += 1
            if i >= n or src[i] not in "0123":
                raise S1Error(f"第 {line} 行：{ch}{tape+1}= 后应为字节下标 0..3")
            ins.append(Ins(ch, tape, int(src[i]), "adj", line))
            i += 1
        elif ch in _OPERAND_OPS:            # supports #immediate / @absolute index / adjacent
            if i < n and src[i] == "#":
                i += 1
                val, i = _read_literal(src, i, line)
                ins.append(Ins(ch, tape, val & MASK32, "imm", line))
            elif i < n and src[i] in "@%":
                marker = src[i]
                if marker == "%" and ch not in "fF":
                    raise S1Error(f"第 {line} 行：只有 f/F 支持 % 24 位间接寻址")
                i += 1
                j = i
                while j < n and src[j].isdigit():
                    j += 1
                if j == i:
                    raise S1Error(f"第 {line} 行：{ch}{tape+1}{marker} 后应为十进制单元下标")
                form = "abs24" if marker == "%" else "abs"
                ins.append(Ins(ch, tape, int(src[i:j], 10), form, line))
                i = j
            else:
                ins.append(Ins(ch, tape, None, "adj", line))
        else:
            ins.append(Ins(ch, tape, None, "adj", line))

    stack: list[int] = []
    for idx, it in enumerate(ins):
        if it.op in "[{":
            stack.append(idx)
        elif it.op in "]}":
            if not stack or ins[stack[-1]].op != ("[" if it.op == "]" else "{"):
                raise S1Error(f"第 {it.pos} 行：括号 {it.op!r} 没有匹配的开头")
            o = stack.pop()
            ins[o].match = idx
            it.match = o
    if stack:
        bad = ins[stack[-1]]
        raise S1Error(f"第 {bad.pos} 行：'{bad.op}{bad.tape+1}' 没有匹配的结束括号")
    return ins


@dataclass
class Result:
    out: bytes
    steps: int
    tapes: list
    ptrs: list


def _s32(v: int) -> int:
    return v - (1 << 32) if v & 0x80000000 else v


def run(src: str, input_bytes: bytes | None = b"", limit: int = 0,
        tape0: int = 1 << 16, trace: bool = False) -> Result:
    """Execute a stage1 program. With limit>0, exceeding that many steps raises
    S1Error (guards against runaway execution)."""
    ins = parse(src)
    T = [[0] * tape0 for _ in range(3)]
    P = [0, 0, 0]
    pc = 0
    steps = 0
    out = bytearray()
    ip = 0
    n = len(ins)

    def cur(t: int) -> int:
        p = P[t]
        if p < 0:
            raise S1Error(f"步 {steps}：磁带{t+1} 指针 < 0")
        if p + 1 >= len(T[t]):                       # need P and P+1
            T[t].extend([0] * max(len(T[t]), 64, p + 2 - len(T[t])))
        return p

    while pc < n:
        it = ins[pc]
        op, t = it.op, it.tape
        tp = T[t]
        steps += 1
        if limit and steps > limit:
            raise S1Error(f"超过步数上限 {limit}")

        # ---- §1.1 basics ----
        if op == "+":
            p = cur(t); tp[p] = (tp[p] + 1) & MASK32
        elif op == "-":
            p = cur(t); tp[p] = (tp[p] - 1) & MASK32
        elif op == ">":
            P[t] += 1 if it.arg is None else it.arg
        elif op == "<":
            P[t] -= 1 if it.arg is None else it.arg
            if P[t] < 0:
                raise S1Error(f"步 {steps}：磁带{t+1} 向左移动越界")
        elif op in "[{":
            p = cur(t)
            if (tp[p] if op == "[" else tp[p] & 255) == 0:
                pc = it.match
        elif op in "]}":
            p = cur(t)
            if (tp[p] if op == "]" else tp[p] & 255) != 0:
                pc = it.match
        elif op == ".":
            p = cur(t); out.append(tp[p] & 0xFF)
        elif op == ",":
            p = cur(t)
            if input_bytes is None:
                b = (sys.stdin.buffer.read(1) or b"\0")[0]
            else:
                b = input_bytes[ip] if ip < len(input_bytes) else 0
            ip += 1
            tp[p] = b & 0xFF

        # ---- §3.1 binary, O handled according to form ----
        elif op in "qr&|^*duest":
            p = cur(t)
            if it.form == "imm":                 # immediate form: compute directly
                h = it.arg
                c = tp[p]
                if op == "q":   tp[p] = (c + h) & MASK32
                elif op == "r": tp[p] = (c - h) & MASK32
                elif op == "&": tp[p] = c & h
                elif op == "|": tp[p] = c | h
                elif op == "^": tp[p] = c ^ h
                elif op == "*": tp[p] = (c * h) & MASK32
                elif op == "u": tp[p] = (c * h) >> 32
                elif op == "d": tp[p] = MASK32 if h == 0 else (c // h) & MASK32
                elif op == "e": tp[p] = c if h == 0 else (c % h) & MASK32
                elif op == "s": tp[p] = 1 if _s32(c) < _s32(h) else 0
                elif op == "t": tp[p] = 1 if c < h else 0
            else:
                if it.form == "abs":             # absolute index, O is not cleared
                    if it.arg >= len(tp):
                        tp.extend([0] * (max(it.arg + 1, len(tp)) - len(tp)))
                    oi = it.arg
                    clear_o = False
                else:                            # adjacent, O is cleared
                    oi = p + 1
                    clear_o = True
                o = tp[oi]
                if op == "q":   tp[p] = (tp[p] + o) & MASK32
                elif op == "r": tp[p] = (tp[p] - o) & MASK32
                elif op == "&": tp[p] = tp[p] & o
                elif op == "|": tp[p] = tp[p] | o
                elif op == "^": tp[p] = tp[p] ^ o
                elif op == "*": tp[p] = (tp[p] * o) & MASK32
                elif op == "u": tp[p] = (tp[p] * o) >> 32
                elif op == "d": tp[p] = MASK32 if o == 0 else (tp[p] // o) & MASK32
                elif op == "e": tp[p] = tp[p] if o == 0 else (tp[p] % o) & MASK32
                elif op == "s": tp[p] = 1 if _s32(tp[p]) < _s32(o) else 0
                elif op == "t": tp[p] = 1 if tp[p] < o else 0
                if clear_o:
                    tp[oi] = 0

        # ---- §3.2 unary ----
        elif op == "~":
            p = cur(t); tp[p] = (~tp[p]) & MASK32
        elif op == "g":
            p = cur(t); tp[p] = (tp[p] << 1) & MASK32
        elif op == "h":
            p = cur(t); tp[p] >>= 1
        elif op == "i":
            p = cur(t); tp[p] = (_s32(tp[p]) >> 1) & MASK32
        elif op == "n":
            p = cur(t); tp[p] = 1 if tp[p] == 0 else 0
        elif op == "z":
            p = cur(t); tp[p] = 0

        # ---- §3.3 transfers ----
        elif op == "c":
            p = cur(t)
            if it.form == "abs":
                if it.arg >= len(tp):
                    tp.extend([0] * (max(it.arg + 1, len(tp)) - len(tp)))
                tp[p] = tp[it.arg]
            else:
                tp[p] = tp[p + 1]
        elif op == "w":
            p = cur(t)
            if it.form == "abs":
                if it.arg >= len(tp):
                    tp.extend([0] * (max(it.arg + 1, len(tp)) - len(tp)))
                tp[it.arg] = tp[p]
            else:
                tp[p + 1] = tp[p]
        elif op == "x":
            p = cur(t); tp[p], tp[p + 1] = tp[p + 1], tp[p]
        elif op == "Y":
            start, data = it.arg
            cells = [int.from_bytes(data[i:i + 4], "little") for i in range(0, len(data), 4)]
            end = start + len(cells)
            if end > len(tp):
                tp.extend([0] * (end - len(tp)))
            tp[start:end] = cells
        elif op in "fF":
            if it.form not in ("abs", "abs24") or it.arg < 256:
                raise S1Error(f"第 {it.pos} 行：间接访存基址至少为 256")
            if it.form == "abs24" and it.arg < 65536:
                raise S1Error(f"第 {it.pos} 行：24 位间接访存基址至少为 65536")
            p = cur(t)
            mask = 0xFFFFFF if it.form == "abs24" else 65535
            target = it.arg + (tp[p] & mask)
            if target >= len(tp):
                tp.extend([0] * (target + 1 - len(tp)))
            if op == "f":
                tp[p + 1] = tp[target]
            else:
                tp[target] = tp[p + 1]

        # ---- §4 immediates ----
        elif op in _IMM_OPS:
            p = cur(t)
            h = it.arg
            v = tp[p]
            if op == "k":   v = h
            elif op == "a": v = (v + h) & MASK32
            elif op == "b": v = (v - h) & MASK32
            elif op == "A": v = v & h
            elif op == "O": v = v | h
            elif op == "X": v = v ^ h
            elif op == "M": v = (v * h) & MASK32
            elif op == "D": v = MASK32 if h == 0 else (v // h) & MASK32
            elif op == "E": v = v if h == 0 else (v % h) & MASK32
            elif op == "G": v = 0 if h >= 32 else (v << h) & MASK32
            elif op == "H": v = 0 if h >= 32 else v >> h
            elif op == "I": v = (0xFFFFFFFF if _s32(v) < 0 else 0) if h >= 32 \
                                else (_s32(v) >> h) & MASK32
            elif op == "L": v = 1 if v < h else 0
            elif op == "J": v = 1 if _s32(v) < _s32(h) else 0
            tp[p] = v & MASK32

        # ---- §5 byte lanes ----
        elif op == "p":                         # O = byte j of C
            p = cur(t)
            tp[p + 1] = (tp[p] >> (8 * it.arg)) & 0xFF
        elif op == "P":                         # byte j of C = low byte of O
            p = cur(t)
            sh = 8 * it.arg
            tp[p] = ((tp[p] & (~(0xFF << sh) & MASK32))
                     | ((tp[p + 1] & 0xFF) << sh)) & MASK32
        else:
            raise S1Error(f"未知指令 {op!r}")

        if trace:
            print(f"[{steps:8d}] pc={pc:6d} {op}{t+1} "
                  f"P={P} C={[tp[P[k]] if 0 <= P[k] < len(tp) else 0 for k in range(3)]}")
        pc += 1

    return Result(bytes(out), steps, T, P)


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 1
    path = argv[1]
    inp = None  # by default the CLI reads stdin on demand; --input uses the file contents.
    limit = 0
    trace = False
    dumps: list[str] = []
    i = 2
    while i < len(argv):
        a = argv[i]
        if a == "--input":
            inp = open(argv[i + 1], "rb").read(); i += 2
        elif a == "--limit":
            limit = int(argv[i + 1]); i += 2
        elif a == "--trace":
            trace = True; i += 1
        elif a == "--dump":
            dumps.append(argv[i + 1]); i += 2
        else:
            print(f"未知参数 {a}", file=sys.stderr); return 1
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        src = f.read()
    try:
        r = run(src, inp, limit=limit, trace=trace)
    except S1Error as e:
        print(f"[ref_s1] 错误：{e}", file=sys.stderr); return 2
    sys.stdout.buffer.write(r.out)
    sys.stdout.buffer.flush()
    print(f"\n[ref_s1] steps={r.steps} out={len(r.out)}B ptrs={r.ptrs}",
          file=sys.stderr)
    for d in dumps:
        t, lo, hi = d.split(":")
        tt = int(t) - 1
        for k in range(int(lo), int(hi)):
            print(f"T{t}[{k}] = {r.tapes[tt][k]}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
