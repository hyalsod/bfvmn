#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tools/bfref.py —— 标准 Brainfuck 参考解释器（Python）。

只用于**生成器自测**（小规模、要快、要能断言）。生产运行请用 `tools/bf_run.c`。

语义：8 位环绕 cell；磁带双向可增长、初值 0；`<` 越界到负地址报错。
"""

from __future__ import annotations


class BFError(Exception):
    pass


def run(bf: str, inp: bytes = b"", limit: int = 0,
        tape_size: int = 1 << 20) -> tuple[bytes, int]:
    """执行 BF，返回 (输出, 步数)。"""
    ops = [c for c in bf if c in "><+-.,[]"]
    jump: dict[int, int] = {}
    st: list[int] = []
    for i, c in enumerate(ops):
        if c == "[":
            st.append(i)
        elif c == "]":
            if not st:
                raise BFError(f"多余的 ']' @ {i}")
            o = st.pop()
            jump[o] = i
            jump[i] = o
    if st:
        raise BFError(f"'[' @ {st[-1]} 未闭合")

    tape = bytearray(tape_size)
    p = 0
    pc = 0
    n = 0
    out = bytearray()
    ip = 0
    L = len(ops)
    while pc < L:
        c = ops[pc]
        n += 1
        if limit and n > limit:
            raise BFError(f"超过步数上限 {limit}")
        if c == "+":
            tape[p] = (tape[p] + 1) & 0xFF
        elif c == "-":
            tape[p] = (tape[p] - 1) & 0xFF
        elif c == ">":
            p += 1
            if p >= len(tape):
                tape.extend(b"\x00" * len(tape))
        elif c == "<":
            p -= 1
            if p < 0:
                raise BFError(f"步 {n}：指针 < 0")
        elif c == ".":
            out.append(tape[p])
        elif c == ",":
            tape[p] = inp[ip] if ip < len(inp) else 0
            ip += 1
        elif c == "[":
            if tape[p] == 0:
                pc = jump[pc]
        elif c == "]":
            if tape[p] != 0:
                pc = jump[pc]
        pc += 1
    return bytes(out), n


def run_tape(bf: str, inp: bytes = b"", limit: int = 0,
             tape_size: int = 1 << 20) -> tuple[bytearray, int, bytes]:
    """执行 BF，额外返回整条磁带（用于检查生成器写过的格子）。"""
    ops = [c for c in bf if c in "><+-.,[]"]
    jump: dict[int, int] = {}
    st: list[int] = []
    for i, c in enumerate(ops):
        if c == "[":
            st.append(i)
        elif c == "]":
            o = st.pop()
            jump[o] = i
            jump[i] = o
    tape = bytearray(tape_size)
    p = 0
    pc = 0
    n = 0
    out = bytearray()
    ip = 0
    L = len(ops)
    while pc < L:
        c = ops[pc]
        n += 1
        if limit and n > limit:
            raise BFError(f"超过步数上限 {limit}")
        if c == "+":
            tape[p] = (tape[p] + 1) & 0xFF
        elif c == "-":
            tape[p] = (tape[p] - 1) & 0xFF
        elif c == ">":
            p += 1
        elif c == "<":
            p -= 1
            if p < 0:
                raise BFError(f"步 {n}：指针 < 0")
        elif c == ".":
            out.append(tape[p])
        elif c == ",":
            tape[p] = inp[ip] if ip < len(inp) else 0
            ip += 1
        elif c == "[":
            if tape[p] == 0:
                pc = jump[pc]
        elif c == "]":
            if tape[p] != 0:
                pc = jump[pc]
        pc += 1
    return tape, n, bytes(out)
