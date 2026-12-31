#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stage2/rv32i_to_s1.py -- compile a flat RV32I image into a stage1 program.

## Inputs
A flat binary image (RV32I machine code, little-endian) produced by
`stage2/rvasm.py`, plus its symbol table JSON and section metadata.

## Output
A stage1 program that `stage1/s1_to_bf.py` can compile into standard
Brainfuck.  See DESIGN.md for the stage split, LOWERING.md for the
stage1 -> stage0 mapping, stage2/README_rvasm.md for the assembler and
SYSCALLS.md for the Linux RV32 syscall convention.

## Memory layout (stage1 tape1 / tape2)

    tape1 cell 0..31      x0..x31 (RV32I general registers; x0 is always 0 and never written)
    tape1 cell 32..40     scratch t0..t8
    tape1 cell 41..47     NEXT, GUARD, MATCHFLAG, RUN, EXIT, PC, DVAL
    tape1 cell 48..63     dynamic memory-service state and partition flags
    tape1 cell 64..130    Linux syscall state (linux_syscalls.py)
    tape1 cell 256+k      mapped memory word k (one word per cell, little-endian bytes)

Mapped words include RAM, writable image sections, read-only data and
executable image words.  Each contiguous run is split into `MemoryBank`s of at
most `MEM_BANK_WORDS` (1 << 24) words; banks up to 65536 words use stage1's
16-bit `f1@base_cell` / `F1@base_cell`, larger banks use the 24-bit
`f1%base_cell` / `F1%base_cell`.  Known addresses use direct cell offsets
when all writable words are nearby. Distant and dynamic accesses select a
bank through `f`/`F`, and partial-mask boundary words use a small fallback
tree. Large zero-filled regions are kept as ranges. They follow ordinary
cells except in kernel mode, where ROM precedes the sparse writable image
and writable memory stays in guest address order. Initialization writes
nonzero words in chunks of at most
`INIT_CHUNK_WORDS` words.

## Control flow

RV32I is an arbitrary CFG while stage1 only has loops, no goto.  Approach:

1. Split the image into basic blocks at **jump targets**, dynamic loads/stores
   and Linux ecall instructions.
2. Guard each block with a comparison of NEXT and its start address.
   Large images partition addresses before testing a short run of guards.
3. Dispatch blocks and shared services inside RUN. Direct jumps write a
   known address into NEXT, indirect jumps supply a computed address.
   A forward edge within a leaf can reach another guard in the same pass.

Dynamic loads and stores call shared read and write services so their
indexed memory expansions appear once per service. The saved continuation
address selects the next block after the service completes.

## Why compile directly instead of writing an interpreter

An RV32I interpreter written in stage1 would have to "read the instruction
word at PC + decode + dispatch" for every instruction, costing roughly 100+
stage1 instructions per RV32I instruction.  Compiling directly leaves only the
real work per instruction, and decoding happens in the **generator (Python)**
using host integer arithmetic, with zero runtime overhead.
"""

from __future__ import annotations

import json
import struct
import sys
from bisect import bisect_left, bisect_right
from functools import lru_cache
from itertools import chain
from pathlib import Path
from collections.abc import Callable, Iterator, Mapping
from linux_syscalls import LinuxSyscallsMixin

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

MASK32 = 0xFFFFFFFF

OP_LUI, OP_AUIPC, OP_JAL, OP_JALR = 0x37, 0x17, 0x6F, 0x67
OP_BRANCH, OP_LOAD, OP_STORE = 0x63, 0x03, 0x23
OP_IMM, OP_REG, OP_MISC = 0x13, 0x33, 0x0F
OP_SYSTEM = 0x73
OP_AMO = 0x2F


def sext(v: int, bits: int) -> int:
    m = 1 << (bits - 1)
    v &= (1 << bits) - 1
    return (v ^ m) - m


def decode(word: int) -> dict:
    op = word & 0x7F
    d = {"op": op, "rd": (word >> 7) & 0x1F, "f3": (word >> 12) & 0x7,
         "rs1": (word >> 15) & 0x1F, "rs2": (word >> 20) & 0x1F,
         "f7": (word >> 25) & 0x7F, "word": word}
    if op == OP_LUI:
        d.update(kind="lui", imm=word & 0xFFFFF000)
    elif op == OP_AUIPC:
        d.update(kind="auipc", imm=word & 0xFFFFF000)
    elif op == OP_JAL:
        imm = (((word >> 31) & 1) << 20) | (((word >> 12) & 0xFF) << 12) \
            | (((word >> 20) & 1) << 11) | (((word >> 21) & 0x3FF) << 1)
        d.update(kind="jal", imm=sext(imm, 21))
    elif op == OP_JALR:
        d.update(kind="jalr", imm=sext(word >> 20, 12))
    elif op == OP_BRANCH:
        imm = (((word >> 31) & 1) << 12) | (((word >> 7) & 1) << 11) \
            | (((word >> 25) & 0x3F) << 5) | (((word >> 8) & 0xF) << 1)
        d.update(kind="branch", imm=sext(imm, 13))
    elif op == OP_LOAD:
        d.update(kind="load", imm=sext(word >> 20, 12))
    elif op == OP_STORE:
        imm = (((word >> 25) & 0x7F) << 5) | ((word >> 7) & 0x1F)
        d.update(kind="store", imm=sext(imm, 12))
    elif op == OP_IMM:
        d.update(kind="imm", imm=sext(word >> 20, 12))
    elif op == OP_REG:
        d.update(kind="reg")
    elif op == OP_SYSTEM:
        d.update(kind="system")
    elif op == OP_AMO:
        d.update(kind="amo", funct5=(word >> 27) & 0x1F)
    elif op == OP_MISC:
        d.update(kind="fence")
    else:
        d.update(kind="unknown")
    return d



# =========================================================================== #
# Expanded RAM (the basis for implementing load/store)
# =========================================================================== #
class FlatRAM:
    """Writable contiguous stack and workspace; each word maps to one stage1 cell."""

    def __init__(self, base_cell: int, nwords: int, indexed: bool = True):
        self.base_cell = base_cell
        self.nwords = nwords
        self.indexed = indexed

    def cell(self, word_index: int) -> int:
        return self.base_cell + word_index


class MemoryBank:
    """A contiguous run of fully mapped RV32 words mapped to consecutive stage1 cells.

    ``start_word`` is ``byte_address >> 2``; word ``start_word + i`` lives in
    stage1 cell ``base_cell + i``.  Banks are capped at ``MEM_BANK_WORDS``
    words and accessed with stage1's indirect ``f``/``F`` at a base cell
    >= 256; banks larger than 65536 words use the 24-bit ``%`` form and start
    at a base cell >= 65536.
    """

    __slots__ = ("start_word", "nwords", "base_cell")

    def __init__(self, start_word: int, base_cell: int, nwords: int = 1):
        self.start_word = start_word
        self.base_cell = base_cell
        self.nwords = nwords


class _SparseWords(Mapping[int, int]):
    """Read-only word table with implicit full words in zero-filled banks.

    Keys are aligned guest byte addresses. A bank contributes a constant
    for masks and initial values, or consecutive stage1 cell numbers when
    fill is None. Iteration remains available for inspecting guest memory.
    Code generation visits only the explicit entries and the banks.
    """

    def __init__(self, explicit: dict[int, int], banks: dict[int, MemoryBank],
                 fill: int | None):
        self.explicit = explicit
        self._banks = banks
        self._starts = sorted(banks)
        self._fill = fill

    def __getitem__(self, addr: int) -> int:
        value = self.explicit.get(addr)
        if value is not None:
            return value
        i = bisect_right(self._starts, addr) - 1
        if i >= 0 and addr % 4 == 0:
            start = self._starts[i]
            bank = self._banks[start]
            offset = (addr - start) // 4
            if offset < bank.nwords:
                return bank.base_cell + offset if self._fill is None else self._fill
        raise KeyError(addr)

    def __iter__(self) -> Iterator[int]:
        yield from self.explicit
        for start, bank in self._banks.items():
            yield from range(start, start + bank.nwords * 4, 4)

    def __len__(self) -> int:
        return len(self.explicit) + sum(bank.nwords for bank in self._banks.values())

# =========================================================================== #
# stage1 code emitter
# =========================================================================== #
class Emit:
    """Generate stage1 text while tracking the head position on all three tapes.

    stage1's `>N`/`<N` (optionally with a cell count) are relative moves, but
    the **head position is known at compile time** (loops must be balanced), so
    this emitter maintains `pos[3]` and `at(tape, cell)` emits the minimal
    relative move.

    Every instruction is designed to end with a deterministic head position,
    so the tracking stays exact.
    """

    def __init__(self):
        self.lines: list[str] = []
        # Owner tags corresponding one-to-one with `lines` (used for the code
        # heatmap): `insn:0x...` / `guard:0x...` / `init` / `dispatch` / `mem:load` ...
        self.owners: list[str] = []
        self.owner = "init"
        self.pos = [0, 0, 0]
        self.n = 0

    def set_owner(self, owner: str) -> None:
        self.owner = owner

    def _append_line(self, s: str) -> None:
        self.lines.append(s)
        self.owners.append(self.owner)

    # ---------- basics ----------
    def at(self, tape: int, cell: int) -> None:
        """Move the head of `tape` to `cell`."""
        assert cell >= 0
        d = cell - self.pos[tape]
        t = tape + 1
        if d:
            op = f">{t}" if d > 0 else f"<{t}"
            count = abs(d)
            self._append_line(f"{op}#{count}" if count > 2 else op * count)
        self.pos[tape] = cell

    def raw(self, s: str) -> None:
        self._append_line(s)

    def unique(self, p: str) -> str:
        self.n += 1
        return f"{p}{self.n}"

    def code(self) -> str:
        return "\n".join(x for x in self.lines if x)

    def owner_lines(self) -> list[str]:
        """Return owner tags matching each non-empty line of :meth:`code` one-to-one."""
        return [o for x, o in zip(self.lines, self.owners) if x]

    # ---------- registers / cells ----------
    # Cells 0..31 are the RV32 register file, so x0..x31 stay at fixed low
    # addresses (tests and heatmaps rely on that).  Everything the hot paths
    # touch repeatedly is packed immediately after it: a stage1 cell costs
    # 64 BF cells of head movement, so distance between cooperating cells is
    # the dominant cost of the generated code.
    REG = 0          # x0..x31
    T0 = 32
    T1 = 33
    T2 = 34
    T3 = 35
    T4 = 36
    T5 = 37
    T6 = 38
    T7 = 39
    T8 = 40
    NEXT = 41          # successor byte address or service number
    GUARD = 42         # block guard flag, adjacent to NEXT
    MATCHFLAG = 43     # dispatch partition flag, adjacent to NEXT
    RUN = 44           # outer dispatch loop flag
    EXIT = 45          # ecall exit status
    PC = 46            # reserved for debug/heatmap metadata
    DVAL = 47          # target address for the indirect-jump service

    # Dynamic memory-service state remains valid throughout a service call.
    MEM_ADDR = 48
    MEM_VALUE = 49
    MEM_COUNT = 50
    MEM_KIND = 51
    MEM_RD = 52
    MEM_RETURN = 53
    MEM_WORD = 54
    MEM_BYTE = 55
    MEM_MASK = 56
    MEM_TMP = 57
    MEM_INDEX = 58      # index cell for f/F; the next cell is the operand/result
    MEM_INDEX_OP = 59   # must stay adjacent to MEM_INDEX
    MEM_WINDEX = 60     # word address (byte address >> 2)
    MEM_BFLAG = 61      # bank-tree partition flag, adjacent to MEM_WINDEX
    MEM_RFLAG = 62      # bank range-check flag
    DISP2 = 63          # second dispatch partition flag (right branch)

    # NEXT holds the byte address of the next block.  Service IDs use values
    # outside the RV32 address space so they never collide with block starts.
    SERVICE_BASE = 0xFFFF0000
    SERVICE_LOAD = SERVICE_BASE + 0
    SERVICE_STORE = SERVICE_BASE + 1
    SERVICE_END = SERVICE_BASE + 2
    SERVICE_LINUX = SERVICE_BASE + 3
    SERVICE_ATOMIC = SERVICE_BASE + 5

    # RV32A service and CSR file state (cells 131..149; Linux syscall state ends at 130).
    ATOM_OLD = 131
    ATOM_NEW = 132
    ATOM_OP = 133
    ATOM_RSV_ADDR = 134
    ATOM_RSV_VALID = 135
    ATOM_TMP = 136
    ATOM_TMP2 = 137
    MTIME_LO = 138
    MTIME_HI = 139
    MTIMECMP_LO = 140
    MTIMECMP_HI = 141
    CSR_BASE = 150       # CSRs used by the image occupy cells 150..255

    @staticmethod
    def reg(i: int) -> int:
        return Emit.REG + i          # Each register occupies one stage1 cell (32 bits)

    @staticmethod
    def ram(i: int) -> int:
        return i

    # ---------- common operations ----------
    def zero(self, cell: int, tape: int = 0) -> None:
        self.at(tape, cell)
        self.raw(f"z{tape+1}")

    def setc(self, cell: int, v: int, tape: int = 0) -> None:
        self.at(tape, cell)
        self.raw(f"k{tape+1}#0x{v & MASK32:08x}")

    def copy(self, dst: int, src: int, tape: int = 0,
             sp: int | None = None) -> None:
        """dst = src (src preserved). The head **stays on dst** when done."""
        if dst == src:
            return
        self.at(tape, dst)
        self.raw(f"c{tape+1}@{src}")

    def write(self, dst: int, src: int) -> None:
        """dst = src; the stage1 head stays on src, avoiding positioning instructions in the middle of the code."""
        if dst == src:
            return
        self.at(0, src)
        self.raw(f"w1@{dst}")

    def add_to(self, dst: int, src: int, tape: int = 0) -> None:
        """dst += src (src preserved)."""
        self.at(tape, dst)
        self.raw(f"q{tape+1}@{src}")

    def sub_from(self, dst: int, src: int, tape: int = 0) -> None:
        """dst -= src (src preserved)."""
        self.at(tape, dst)
        self.raw(f"r{tape+1}@{src}")

    def and_to(self, dst: int, src: int, tape: int = 0) -> None:
        self.at(tape, dst)
        self.raw(f"&{tape+1}@{src}")

    def or_to(self, dst: int, src: int, tape: int = 0) -> None:
        self.at(tape, dst)
        self.raw(f"|{tape+1}@{src}")

    def xor_to(self, dst: int, src: int, tape: int = 0) -> None:
        self.at(tape, dst)
        self.raw(f"^{tape+1}@{src}")

    def addi(self, cell: int, v: int, tape: int = 0) -> None:
        """cell += v (constant). Even when v==0 the head is still positioned so later operations stay correct."""
        self.at(tape, cell)
        if v:
            self.raw(f"a{tape+1}#0x{v & MASK32:08x}")

    def shl(self, cell: int, n: int, tape: int = 0) -> None:
        self.at(tape, cell)
        self.raw(f"G{tape+1}#0x{n:08x}")

    def shr(self, cell: int, n: int, tape: int = 0) -> None:
        self.at(tape, cell)
        self.raw(f"H{tape+1}#0x{n:08x}")

    def sar(self, cell: int, n: int, tape: int = 0) -> None:
        self.at(tape, cell)
        self.raw(f"I{tape+1}#0x{n:08x}")

    def not_(self, cell: int, tape: int = 0) -> None:
        self.at(tape, cell)
        self.raw(f"~{tape+1}")

    def out(self, cell: int, tape: int = 0) -> None:
        self.at(tape, cell)
        self.raw(f".{tape+1}")

    def inp(self, cell: int, tape: int = 0) -> None:
        self.at(tape, cell)
        self.raw(f",{tape+1}")

    def loop_open(self, cell: int, tape: int = 0) -> None:
        self.at(tape, cell)
        self.raw(f"[{tape+1}")

    def loop_close(self, cell: int, tape: int = 0) -> None:
        self.at(tape, cell)
        self.raw(f"]{tape+1}")

    def flag_open(self, cell: int) -> None:
        self.at(0, cell)
        self.raw("{1")

    def flag_close(self, cell: int) -> None:
        self.at(0, cell)
        self.raw("}1")


    # ---------- expanded indirect addressing (basis for load/store) ----------
    # stage1 has no runtime pointers, but we can **treat every RAM slot as a
    # static cell**, then compare the runtime index against each slot in turn
    # and conditionally read/write the matching slot.
    # Cost is O(number of slots), but the slot count is a compile-time constant,
    # so it is constant.
    def eq_const(self, src: int, k: int, out: int, scratch: int) -> None:
        """out = (src == k) ? 1 : 0.  src is preserved; k is a compile-time constant.

        Implementation: out = src ^ k ; out = (out == 0).  The polyfill fuses
        `X#k` followed by `L#1` into a single equality test, so keeping the two
        instructions adjacent matters.
        """
        self.copy(out, src)
        if k:
            self.at(0, out)
            self.raw(f"X1#0x{k & MASK32:08x}")
        self.at(0, out)
        self.raw("L1#0x00000001")        # out = (out < 1) = (out == 0)

    def if_assign(self, dst: int, src: int, cond: int, scratch: int) -> None:
        """If cond is non-zero then dst = src (cond and src are preserved).

        ## Key point: the loop-condition cell must be a separate cell
        `scratch = cond` then `scratch[ scratch- dst=src ]` -- the loop body
        only touches dst, not scratch, so `]` exits normally.  If cond itself
        were used as the loop condition and modified in the body, it would loop
        forever (observed in practice in this project).
        """
        self.copy(scratch, cond)
        self.flag_open(scratch)
        self.zero(scratch)
        self.copy(dst, src)
        self.flag_close(scratch)

    def if_assign_const(self, dst: int, k: int, cond: int,
                        scratch: int) -> None:
        """If cond is non-zero then dst = k (constant)."""
        self.copy(scratch, cond)
        self.flag_open(scratch)
        self.zero(scratch)
        self.setc(dst, k)
        self.flag_close(scratch)

    # ---------- predicate helpers ----------
    def is_zero(self, dst: int, src: int, tape: int = 0) -> None:
        """dst = (src == 0) ? 1 : 0.  src is preserved."""
        self.copy(dst, src, tape)
        self.at(tape, dst)
        self.raw(f"L{tape+1}#0x00000001")     # C = (C < 1) = iszero

    def is_nonzero(self, dst: int, src: int, tape: int = 0) -> None:
        """dst = (src != 0) ? 1 : 0.  src is preserved.

        Compute iszero (1/0) first, then XOR with 1 to get 1-iszero -- valid
        for 0/1 values.
        """
        self.is_zero(dst, src, tape)
        self.at(tape, dst)
        self.raw(f"X{tape+1}#0x00000001")

    def if_cell(self, cond: int, body, then_label: str | None = None,
                tape: int = 0) -> None:
        """Execute body() when `cond` is non-zero.

        `cond` is a stage1 cell (32 bits).  Since `[N` skips when the cell is
        0, plain `[N`/`]N` would suffice -- but **the loop body must clear cond**
        or it loops forever.  So first normalize to 0/1 with is_nonzero, then
        clear it at the start of the loop body.
        """
        f = self.T2                      # dedicated flag cell
        self.e.is_nonzero(f, cond, tape)
        self.flag_open(f)
        self.zero(f)
        body()
        self.flag_close(f)

    def if_else_cell(self, cond: int, then_body, else_body,
                     tape: int = 0) -> None:
        """Run then_body when cond is non-zero, otherwise else_body."""
        f, nf = self.T1, self.T2
        self.e.is_nonzero(f, cond, tape)
        self.e.is_zero(nf, cond, tape)
        self.flag_open(f)
        self.zero(f)
        then_body()
        self.flag_close(f)
        self.flag_open(nf)
        self.zero(nf)
        else_body()
        self.flag_close(nf)

# =========================================================================== #
# RV32I -> stage1 compiler
# =========================================================================== #
class RV32Compiler(LinuxSyscallsMixin):
    """Compile a RV32I image into a stage1 program.

    NEXT holds a byte address or service number. RUN is a one-byte flag
    that stays set until termination. A large block table uses unsigned
    range tests to select a small group, then exact address comparisons
    to enter blocks. The body must leave the guard clear at its exit.
    """

    #: Default start address of the stack and workspace; moves automatically if
    #: the image overlaps this range.
    RAM_BASE = 0x10000
    #: Number of words in simulated RAM (one stage1 cell per word).  The stack
    #: grows downward from the top, and gcc stack frames commonly use positive
    #: offsets such as `sw ra,60(sp)`, so enough space is needed.
    RAM_WORDS = 64
    #: First stage1 cell of the mapped-memory region.  Cells 0..130 hold the
    #: register file, temporaries, dispatch state and the Linux syscall engine.
    #: stage1's indirect word access ``fN@k``/``FN@k`` requires ``k >= 256``,
    #: so RAM, writable image words and read-only image words all live from
    #: here upward and are addressed through contiguous banks.
    MEM_CELL_BASE = 256
    #: Maximum words per indirect bank.  Banks up to 65536 words use stage1's
    #: 16-bit ``f``/``F`` offset (``@``); larger banks use the 24-bit ``%``
    #: form and start at or above cell 65536. Using the largest bank avoids duplicating
    #: the expansion across many leaves.
    MEM_BANK_WORDS = 1 << 24
    #: Longest ``Y`` initialization run, bounding single stage1 lines for
    #: large images.
    INIT_CHUNK_WORDS = 1024
    # Linux startup memory is separate from the ordinary RAM/workspace range.
    INIT_STACK_LOWER = 256
    INIT_STACK_UPPER = 256
    INIT_ARG_BYTES = 4096
    INIT_MAX_ARGC = 61
    DISPATCH_LIMIT = 64
    DISPATCH_GROUP = 4   # bound the number of full-address equality tests
    STATIC_CELL_MAX = 1024  # max stage1 cell index for static load/store

    def __init__(self, prog_image: bytes, symbols: dict, entry: int,
                 base: int = 0, max_steps_note: str = "",
                 sections: dict | None = None, ram_bytes: int | None = None,
                 linux_syscalls: bool = False, kernel_mode: bool = False):
        self.linux_syscalls = linux_syscalls
        self.kernel_mode = kernel_mode
        self.image = prog_image
        self.symbols = symbols
        self.base = base
        self.entry = entry
        # Block construction, data flow and emission read the same fields.
        # Keep decoded dictionaries private and read-only within this image.
        # Bound the extra storage even for very large executable sections.
        self._decode = lru_cache(maxsize=32768)(decode)
        self.words: dict[int, int] = {}
        # Instructions and data share the RV32 address space; only executable sections are decoded as instructions.
        values: dict[int, int] = {}
        read_masks: dict[int, int] = {}
        write_masks: dict[int, int] = {}
        if not sections:
            sections = {'.text': {'addr': base, 'size': len(prog_image)}}
        ranges = []
        zero_ends: dict[int, int] = {}
        for name, sec in sorted(sections.items(), key=lambda item: item[1]['addr']):
            start = sec['addr']
            end = start + sec['size']
            flags = sec.get('flags')
            executable = ('x' in flags if flags is not None else
                          name.startswith(('.text', '.init', '.fini')))
            nobits = sec.get('nobits', name.startswith(('.bss', '.sbss')))
            writable = ('w' in flags if flags is not None else
                        name.startswith(('.data', '.sdata', '.bss', '.sbss')))
            if not 0 <= start <= end <= 1 << 32:
                raise LowerError(f"节 {name} 的地址范围无效")
            if start == end:
                continue
            if not nobits and (start < base or end > base + len(prog_image)):
                raise LowerError(f"节 {name} 不在镜像内")
            # Check the byte ranges before omitting any zero-filled words.
            if ranges and start < ranges[-1][1]:
                raise LowerError(f"节 {name} 与其他节地址重叠")
            ranges.append((start, end))
            if executable and (start % 4 or end > base + len(prog_image)):
                raise LowerError(f"可执行节 {name} 未对齐或不在镜像内")
            first, stop = (start + 3) & ~3, end & ~3
            if first < stop:
                # Disjoint sections let us decode a whole word just once,
                # sharing the result between instruction and data lookup.
                if writable and nobits and not executable and end - start > 65536 * 4:
                    zero_ends[first] = stop
                else:
                    for word in range(first, stop, 4):
                        value = 0
                        if not nobits or executable:
                            value = struct.unpack_from('<I', prog_image, word - base)[0]
                        if executable:
                            self.words[word] = value
                        values[word] = 0 if nobits else value
                        read_masks[word] = MASK32
                        if writable:
                            write_masks[word] = MASK32
                edges = chain(range(start, first), range(stop, end))
            else:
                edges = range(start, end)
            # A boundary word may combine bytes from sections with different
            # permissions or data, even when the interior is deferred.
            for addr in edges:
                word, shift = addr & ~3, (addr & 3) * 8
                mask = 0xff << shift
                read_masks[word] = read_masks.get(word, 0) | mask
                if writable:
                    write_masks[word] = write_masks.get(word, 0) | mask
                value = 0 if nobits else prog_image[addr - base]
                values[word] = values.get(word, 0) | (value << shift)
        if entry not in self.words:
            raise LowerError(f"入口地址 0x{entry:08x} 不在可执行指令中")
        exec_words = set(self.words)
        csr_numbers: set[int] = set()
        for word in self.words.values():
            if word & 0x7F == OP_SYSTEM and ((word >> 12) & 7) in (1, 2, 3, 5, 6, 7):
                csr_numbers.add((word >> 20) & 0xFFF)
        if len(csr_numbers) > 256 - Emit.CSR_BASE:
            raise LowerError("CSR 数量超过 stage1 单元预留范围")
        self.csr_cells = {num: Emit.CSR_BASE + i
                          for i, num in enumerate(sorted(csr_numbers))}
        self.has_atomic = any(word & 0x7F == OP_AMO for word in self.words.values())
        # gen_mem_call records the widths actually emitted in the blocks.
        # Generate each shared service once, after all its callers are known.
        self._load_widths: set[int] = set()
        self._store_widths: set[int] = set()
        self.e = Emit()
        self.block_ids: dict[int, int] = {}
        self.blocks: list[tuple[int, list[int]]] = []   # (start address, list of instruction addresses)
        self.warnings: list[str] = []
        # Each RAM word occupies one stage1 cell
        if ram_bytes is None:
            ram_bytes = self.RAM_WORDS * 4
        if ram_bytes < 64 or ram_bytes % 4:
            raise LowerError("RAM 大小必须至少为 64 字节，且是 4 的倍数")
        self.ram_base = self.RAM_BASE
        if self.kernel_mode and ranges:
            # Place the compiler's own RAM right after the kernel image so the
            # guest RAM and this RAM form one contiguous writable bank.
            self.ram_base = (max(end for _, end in ranges) + 0xfff) & ~0xfff
        elif any(start < self.ram_base + ram_bytes and end > self.ram_base
                 for start, end in ranges):
            self.ram_base = (max(end for _, end in ranges) + 0xfff) & ~0xfff
        if self.ram_base + ram_bytes > 1 << 32:
            raise LowerError("RAM 地址范围超出 RV32 地址空间")
        memory_cells: dict[int, int] = {}
        self._zero_banks: dict[int, MemoryBank] = {}
        next_cell = self.MEM_CELL_BASE

        def group_runs(addr_list: list[int]) -> Iterator[list[int]]:
            # Each sparse range participates once at its first address.
            cur: list[int] = []
            for a in addr_list:
                if cur and a != zero_ends.get(cur[-1], cur[-1] + 4):
                    yield cur
                    cur = []
                cur.append(a)
            if cur:
                yield cur

        def reserve(nwords: int) -> int:
            # stage1/SPEC.md requires a base >= 65536 for the % form.
            # Keep each allocation on one side of the 16-bit cell boundary.
            nonlocal next_cell
            if next_cell < 65536 and next_cell + nwords > 65536:
                next_cell = 65536
            base = next_cell
            next_cell += nwords
            return base

        def alloc_run(addrs: list[int] | range, cells: dict[int, int]) -> None:
            if not addrs:
                return
            start, last = addrs[0], addrs[-1]
            nwords = (zero_ends.get(last, last + 4) - start) // 4
            base = reserve(nwords)
            if nwords == len(addrs):
                for i, a in enumerate(addrs):
                    cells[a] = base + i
                return
            # Preserve cell adjacency across dense and sparse parts. Split
            # zero spans at bank boundaries relative to the entire run so
            # a dense prefix can coalesce with the first sparse bank.
            for addr in addrs:
                i = (addr - start) // 4
                if addr not in zero_ends:
                    cells[addr] = base + i
                    continue
                stop = (zero_ends[addr] - start) // 4
                while i < stop:
                    size = min(stop - i, self.MEM_BANK_WORDS - i % self.MEM_BANK_WORDS)
                    word = (start >> 2) + i
                    self._zero_banks[word * 4] = MemoryBank(word, base + i, size)
                    i += size

        # Initial stack pointer is the top of RAM, with 64 bytes reserved for
        # the outermost frame.
        if self.linux_syscalls:
            # Keep existing RAM/workspace capacity intact while adding argv.
            # Place the startup area after every image section as well. A
            # sparse image can otherwise have a data section immediately
            # after RAM even when it does not overlap the RAM range itself.
            image_end = max((end for _, end in ranges), default=0)
            init_base = (max(self.ram_base + ram_bytes, image_end) + 0xfff) & ~0xfff
            if init_base + self.INIT_STACK_LOWER + self.INIT_STACK_UPPER + self.INIT_ARG_BYTES > 1 << 32:
                raise LowerError("Linux 启动参数区超出 RV32 地址空间")
            self.init_base = init_base
            self.init_stack_base = init_base
            self.init_stack_bytes = self.INIT_STACK_LOWER + self.INIT_STACK_UPPER
            self.init_arg_base = init_base + self.init_stack_bytes
            self.sp_init = init_base + self.INIT_STACK_LOWER
        else:
            self.init_base = None
            self.init_stack_base = None
            self.init_stack_bytes = 0
            self.init_arg_base = None
            self.sp_init = (self.ram_base + ram_bytes - 64) & ~15

        ram_words = ram_bytes // 4
        ram_addrs = range(self.ram_base, self.ram_base + ram_bytes, 4)
        if ram_words > 65536:
            zero_ends[ram_addrs.start] = ram_addrs.stop
            ram_addrs = range(0)
        for addr in ram_addrs:
            values[addr] = 0
            read_masks[addr] = MASK32
            write_masks[addr] = MASK32
        if self.linux_syscalls:
            init_addrs = range(
                self.init_base,
                self.init_base + self.init_stack_bytes + self.INIT_ARG_BYTES,
                4,
            )
            for addr in init_addrs:
                values[addr] = 0
                read_masks[addr] = MASK32
                write_masks[addr] = MASK32
        self.rom = {a: v for a, v in values.items() if a not in write_masks}
        read_cells: dict[int, int] = {}

        def alloc_rom() -> None:
            # Runtime reads need cells even for code. Place literals first.
            for run in group_runs(sorted(a for a in self.rom if a not in exec_words)):
                alloc_run(run, read_cells)
            for run in group_runs(sorted(a for a in self.rom if a in exec_words)):
                alloc_run(run, read_cells)

        # Keep ROM initialization close even when a kernel needs writable
        # data, BSS and RAM in a single contiguous run. Preserve increasing
        # cell order in read_cells for the Y initialization pass.
        rom_first = self.kernel_mode and bool(zero_ends)
        if rom_first:
            alloc_rom()
        # Give a small stack the first cells. If it would consume the
        # entire static-access window, let the writable pass place RAM in
        # address order so lower-address globals still get direct accesses.
        if not self.kernel_mode and ram_words <= self.STATIC_CELL_MAX - self.MEM_CELL_BASE:
            alloc_run(ram_addrs, memory_cells)
        writable_addrs = (a for a in write_masks if a not in memory_cells)
        sparse_addrs = zero_ends if self.kernel_mode else ()
        for run in group_runs(sorted(chain(writable_addrs, sparse_addrs))):
            alloc_run(run, memory_cells)
        read_cells.update(memory_cells)
        if not rom_first:
            alloc_rom()
        if not self.kernel_mode:
            # Keep small globals and ROM literals close to the registers.
            for start in zero_ends:
                alloc_run([start], memory_cells)

        def mapped(table: dict[int, int], fill: int | None) -> Mapping[int, int]:
            return _SparseWords(table, self._zero_banks, fill) if self._zero_banks else table

        self.memory_values = mapped(values, 0)
        self.read_masks = mapped(read_masks, MASK32)
        self.write_masks = mapped(write_masks, MASK32)
        self.memory_cells = mapped(memory_cells, None)
        self.read_cells = mapped(read_cells, None)
        self.ram = FlatRAM(self.memory_cells[self.ram_base], ram_words, True)
        # Syscall data buffers live in writable RAM/data or read-only data
        # sections.  Executable code words are excluded from the syscall
        # buffer banks so larger programs do not expose code through syscall
        # buffer validation.
        self.exec_words = exec_words
        self.syscall_read_masks = mapped({w: m for w, m in read_masks.items()
                                          if w not in exec_words}, MASK32)
        self.syscall_memory_values = mapped({w: v for w, v in values.items()
                                             if w not in exec_words}, 0)
        self._bank_cache: dict[
            str, tuple[list[MemoryBank], list[int], Mapping[int, int], Mapping[int, int]]] = {}
    # ---------------- basic block partitioning ----------------
    def build_blocks(self, extra_leaders: set[int] | None = None) -> None:
        """Split the image into basic blocks at jump targets."""
        addrs = sorted(self.words)
        self.blocks = []
        self.block_ids = {}
        leaders: set[int] = set(extra_leaders or ())
        if addrs:
            leaders.add(addrs[0])
        leaders.update(a for prev, a in zip(addrs, addrs[1:]) if a != prev + 4)
        # Symbol addresses may be targets of indirect calls/function pointers;
        # make each code symbol a block start so NEXT (an address) can enter it.
        for v in self.symbols.values():
            a = v.get("addr") if isinstance(v, dict) else v
            if isinstance(a, int) and a in self.words:
                leaders.add(a)
        for a in addrs:
            d = self._decode(self.words[a])
            k = d["kind"]
            if k in ("jal", "branch"):
                tgt = a + d["imm"]
                if tgt in self.words:
                    leaders.add(tgt)
                if a + 4 in self.words:
                    leaders.add(a + 4)
            elif k in ("jalr",):
                if a + 4 in self.words:
                    leaders.add(a + 4)
        # entry is also a leader
        if self.entry in self.words:
            leaders.add(self.entry)
        cur: list[int] = []
        blk_start = None
        for a in addrs:
            if a in leaders:
                if cur:
                    self.blocks.append((blk_start, cur))
                cur = [a]
                blk_start = a
            else:
                cur.append(a)
        if cur:
            self.blocks.append((blk_start, cur))
        for i, (st, _) in enumerate(self.blocks):
            self.block_ids[st] = i

    def block_of(self, addr: int) -> int | None:
        return self.block_ids.get(addr)

    # ---------------- generation ----------------
    def gen_linux_init(self) -> None:
        """Request argv from bfr and construct a Linux-style initial stack.

        The request uses the private BFSC_INIT transport marker. The binary
        reply contains BFI1, argc, and length-prefixed argument bytes. Strings
        live in the extra mapped startup region, while argc, argv pointers,
        and the terminating envp word are placed above sp.
        """
        e = self.e
        # These cells overlap syscall scratch state intentionally. Startup is
        # emitted and completed before the dispatch loop or any ecall service.
        INIT_ARGC = 121
        INIT_CURSOR, INIT_AV = 123, 124
        INIT_LEN, INIT_TMP = 125, 126
        INIT_ORIG = 127
        # Keep the compiler-side cap identical to bfr's command-line cap.  A
        # lower value also leaves room for argv[argc] and envp[0] in the upper
        # half of the initial stack if a malformed private reply is supplied.
        max_argc = min((self.INIT_STACK_UPPER - 8) // 4, self.INIT_MAX_ARGC)

        def read_u32(dst: int) -> None:
            e.zero(dst)
            for shift in (0, 8, 16, 24):
                e.inp(INIT_TMP)
                e.at(0, INIT_TMP)
                e.raw("A1#0x000000ff")
                if shift:
                    e.shl(INIT_TMP, shift)
                e.add_to(dst, INIT_TMP)

        init_bank = self.memory_cells[self.init_base]
        init_bank_form = "%" if init_bank >= 65536 else "@"
        init_word_base = self.init_base >> 2

        def store_word(value_cell: int) -> None:
            # MEM_INDEX is a word offset in the contiguous startup bank.
            e.copy(e.MEM_INDEX_OP, value_cell)
            e.at(0, e.MEM_INDEX)
            e.raw(f"F1{init_bank_form}{init_bank}")

        def write_arg_byte() -> None:
            # Strings are byte-addressed and may share a word. Preserve the
            # index across the merge so the store reuses the load address.
            e.copy(e.MEM_ADDR, INIT_CURSOR)
            e.copy(e.MEM_INDEX, INIT_CURSOR)
            e.shr(e.MEM_INDEX, 2)
            e.addi(e.MEM_INDEX, -init_word_base)
            e.raw(f"f1{init_bank_form}{init_bank}")
            e.copy(e.MEM_WORD, e.MEM_INDEX_OP)
            self._merge_mem_lanes(1)
            store_word(e.MEM_WORD)
            e.addi(INIT_CURSOR, 1)

        e.set_owner("linux:init")
        for byte in b"\x1eBFSC_INIT\n":
            e.setc(e.T0, byte)
            e.out(e.T0)
        # The marker is followed by the private binary startup reply header.
        for _ in range(4):
            e.inp(INIT_TMP)
        read_u32(INIT_ARGC)
        # bfr validates this bound before constructing the reply. Clamp a
        # malformed private reply so it cannot walk beyond argv's stack area.
        e.copy(INIT_TMP, INIT_ARGC)
        e.at(0, INIT_TMP)
        e.raw(f"L1#{max_argc + 1} X1#1")
        e.flag_open(INIT_TMP)
        e.zero(INIT_TMP)
        e.setc(INIT_ARGC, max_argc)
        e.flag_close(INIT_TMP)
        e.copy(INIT_ORIG, INIT_ARGC)
        # argc and argv are word-aligned. Keep INIT_AV in bank words,
        # while INIT_CURSOR holds the guest byte address stored in argv.
        sp_word = self.INIT_STACK_LOWER // 4
        e.setc(e.MEM_INDEX, sp_word)
        store_word(INIT_ARGC)
        e.setc(INIT_CURSOR, self.init_arg_base)
        e.setc(INIT_AV, sp_word + 1)
        e.loop_open(INIT_ARGC)
        read_u32(INIT_LEN)
        e.copy(e.MEM_INDEX, INIT_AV)
        store_word(INIT_CURSOR)
        e.loop_open(INIT_LEN)
        e.inp(e.MEM_VALUE)
        write_arg_byte()
        e.addi(INIT_LEN, -1)
        e.loop_close(INIT_LEN)
        e.zero(e.MEM_VALUE)
        write_arg_byte()
        e.addi(INIT_AV, 1)
        e.addi(INIT_ARGC, -1)
        e.loop_close(INIT_ARGC)
        # The startup bank starts zeroed, including argv[argc] and envp[0].
        # Direct main entry also receives argc, argv and envp in registers.
        e.copy(e.reg(10), INIT_ORIG)
        e.setc(e.reg(11), self.sp_init + 4)
        e.copy(INIT_TMP, INIT_ORIG)
        e.addi(INIT_TMP, 1)
        e.shl(INIT_TMP, 2)
        e.setc(e.T0, self.sp_init + 4)
        e.add_to(e.T0, INIT_TMP)
        e.copy(e.reg(12), e.T0)

    def gen(self) -> str:
        # Dynamic memory accesses call a shared service.  No instruction may run
        # until the service returns, so split blocks after these instructions;
        # re-propagate until every dynamic access is at the end of a block.
        extra_leaders: set[int] = set()
        while True:
            self.build_blocks(extra_leaders)
            splits = self.scan_sp_consts()
            if splits:
                # A newly reachable block has no address facts yet. Splitting
                # its loads now could separate another JALR from its base.
                extra_leaders.update(splits)
                continue
            for _, addrs in self.blocks:
                for addr in addrs:
                    word = self.words[addr]
                    op = word & 0x7f
                    if op in (OP_LOAD, OP_STORE):
                        if self._mem_consts.get(addr) is not None:
                            continue
                    elif op == OP_SYSTEM:
                        # EBREAK and MRET change control flow. Linux ECALL
                        # also hands control to a shared service.
                        if not ((word & 0x707f) == OP_SYSTEM and word >> 20 in (1, 0x302)
                                or self.linux_syscalls and word == 0x73):
                            continue
                    elif op != OP_AMO:
                        continue
                    if addr != addrs[-1]:
                        splits.add(addr + 4)
            if not splits:
                break
            extra_leaders.update(splits)
        syscall_numbers = self.linux_syscall_numbers() if self.linux_syscalls else None
        self.has_indirect_jump = False
        e = self.e
        e.set_owner("init")
        # initialization
        e.setc(e.reg(0), 0)                  # x0 is always 0 (RV32I rule)
        if self.kernel_mode:
            # Linux enters at 0x80000000 in M-mode with a1 = DTB address and
            # all other registers zero, matching the reference boot protocol.
            e.setc(e.reg(11), 0x80200000)
            e.setc(e.MTIME_LO, 0)
            e.setc(e.MTIME_HI, 0)
            e.setc(e.MTIMECMP_LO, 0xFFFFFFFF)
            e.setc(e.MTIMECMP_HI, 0xFFFFFFFF)
        else:
            # x1(ra) = sentinel address: main's `ret` jumps here => matches no block
            # => halt.
            #
            # ## Why a sentinel is needed
            # For `return fib(10)` gcc emits `tail fib` (`auipc`+`jalr`) without
            # setting ra.  fib's `ret` (`jalr x0,0(ra)`) therefore uses main's ra.
            # If ra started at 0 and fib happened to be linked at address 0x0, `ret`
            # would **jump back into fib and re-execute** -- observed in practice as
            # an infinite loop (x10 first becomes 55, then is overwritten by the next
            # call).  Using a value that can never equal any block start address as
            # the sentinel fixes this.
            e.setc(e.reg(1), 0xFFFFFFFC)
            # Stack pointer x2 points to the end of simulated RAM (grows downward)
            e.setc(e.reg(2), self.sp_init)
        # Initialise all nonzero mapped words with chunked Y runs.  Chunking
        # bounds a single stage1 line for large images; zero words (RAM and
        # .bss) are left at the tape's default zero value.
        run = bytearray()
        start, last = 0, -2
        run_words = 0
        # reserve() allocates increasing cells. The explicit dictionary
        # preserves that order across both ROM and writable allocations.
        cells = self.read_cells
        if isinstance(cells, _SparseWords):
            cells = cells.explicit
        for addr, cell in cells.items():
            value = self.memory_values[addr]
            if not value:
                continue
            if cell != last + 1 or run_words >= self.INIT_CHUNK_WORDS:
                if run:
                    e.raw(f"Y1@{start}:{run.hex()}")
                run.clear()
                start = cell
                run_words = 0
            run.extend(value.to_bytes(4, "little"))
            last = cell
            run_words += 1
        if run:
            e.raw(f"Y1@{start}:{run.hex()}")
        if self.linux_syscalls:
            self.gen_linux_init()
        e.setc(e.RUN, 1)
        e.setc(e.NEXT, self.entry)
        # Outer dispatch loop: exits naturally once halt clears RUN
        e.set_owner("dispatch")
        e.flag_open(e.RUN)
        if self.kernel_mode:
            e.addi(e.MTIME_LO, 4)
        if len(self.blocks) < self.DISPATCH_LIMIT:
            for i in range(len(self.blocks)):
                self.gen_block_guard(i)
        else:
            self._gen_block_tree(0, len(self.blocks))
        if self._load_widths:
            e.set_owner("mem:load")
            self.gen_mem_service_guard(False)
        if self._store_widths:
            e.set_owner("mem:store")
            self.gen_mem_service_guard(True)
        if self.linux_syscalls:
            e.set_owner("linux:service")
            self.gen_linux_service_guard(syscall_numbers)
        if self.has_atomic:
            e.set_owner("mem:atomic")
            self.gen_atomic_service_guard()
        # Unmatched returns (for example the non-kernel ra sentinel) halt
        # instead of spinning forever with an unchanged NEXT.
        e.set_owner("dispatch")
        e.eq_const(e.NEXT, 0xFFFFFFFC, e.GUARD, e.T5)
        e.flag_open(e.GUARD)
        e.zero(e.GUARD)
        self.halt()
        e.flag_close(e.GUARD)
        e.at(0, e.RUN)
        e.flag_close(e.RUN)
        self.line_owners = e.owner_lines()
        return e.code()

    def _gen_block_tree(self, lo: int, hi: int) -> None:
        """Partition by one address byte, keeping exact guards at the leaves.

        All starts in this range share the bytes above the highest differing
        byte. Split at a change in that byte near the median. A target outside
        the range may reach a leaf, but cannot pass its full-address tests.
        """
        if hi - lo <= self.DISPATCH_GROUP:
            for bid in range(lo, hi):
                self.gen_block_guard(bid)
            return
        differing = self.blocks[lo][0] ^ self.blocks[hi - 1][0]
        shift = ((differing.bit_length() - 1) // 8) * 8
        median = (lo + hi) // 2
        group = self.blocks[median][0] >> shift
        # Equal byte values must all go down the same arm. Tuple comparison
        # puts the one-element search key before any block at that address.
        before = bisect_left(self.blocks, (group << shift,), lo, median)
        after = bisect_left(self.blocks, ((group + 1) << shift,), median, hi)
        mid = min((i for i in (before, after) if lo < i < hi), key=lambda i: abs(i - median))
        self.e.set_owner("dispatch")
        pivot = (self.blocks[mid][0] >> shift) & 255
        self._partition(self.e.NEXT, pivot, self.e.MATCHFLAG,
                        lambda: self._gen_block_tree(lo, mid),
                        lambda: self._gen_block_tree(mid, hi), byte_shift=shift)

    def linux_syscall_numbers(self) -> set[int] | None:
        """Find numbers assigned within each ecall's block, or keep the full table."""
        numbers = {93}  # halt() uses exit even if the original image has no ecall.
        for _, addrs in self.blocks:
            if self.words[addrs[-1]] != 0x73:
                continue
            for addr in reversed(addrs[:-1]):
                d = self._decode(self.words[addr])
                if d['rd'] != 17 or d['kind'] not in ('imm', 'reg', 'load', 'lui', 'auipc'):
                    continue
                if (d['kind'], d['f3'], d['rs1']) != ('imm', 0, 0):
                    return None
                numbers.add(d['imm'] & MASK32)
                break
            else:
                return None
        return numbers

    def gen_block_guard(self, bid: int) -> None:
        """Execute the block body once when NEXT equals its start address."""
        e = self.e
        start = self.blocks[bid][0]
        owner = f"guard:0x{start:08x}"
        e.set_owner(owner)
        e.eq_const(e.NEXT, start, e.GUARD, e.T5)
        e.flag_open(e.GUARD)
        e.zero(e.GUARD)
        self.gen_block_body(bid)
        e.set_owner(owner)
        e.flag_close(e.GUARD)
        # Rejoin the outer loop with a known stage1 head position.
        e.at(0, e.RUN)

    def gen_block_body(self, bid: int) -> None:
        """Generate a block body.

        ## NEXT must be set at the end
        If the block's last instruction is `jal`/`jalr`/branch it has already
        set NEXT.  Otherwise (sequential fall-through) NEXT must be explicitly
        set to the **next block**, or the outer dispatch loop would repeat the
        same block forever -- this is exactly how the dead loop was observed.

        ## A block falling off the end of the image = program end
        `RUN` must be cleared to leave the outer dispatch loop.  Note that
        `clear_cell(RUN)` positions the head itself, but the following
        `at(0, RUN)` must not be removed -- an earlier version emitted 8 more
        `>1` after `z1`, applying the clear to other cells.
        """
        _, addrs = self.blocks[bid]
        # Only x0 is known at every entry, including indirect jumps. Keep
        # this table separate from address analysis and invalidate every
        # register written by a load or potentially changed by a service.
        known = [0] + [None] * 31
        for idx, a in enumerate(addrs):
            self.e.set_owner(f"insn:0x{a:08x}")
            d = self._decode(self.words[a])
            if self.linux_syscalls and self.words[a] == 0x00000073:
                if idx != len(addrs) - 1:
                    raise LowerError("Linux ecall 必须位于基本块末尾")
                self.gen_linux_call(a + 4)
                return
            if d["kind"] in ("load", "store"):
                ca = self.mem_addr_const(bid, idx)
                if ca is not None:
                    if d["kind"] == "load":
                        self.gen_load(d, const_addr=ca)
                        if d["rd"]:
                            known[d["rd"]] = None
                    else:
                        self.gen_store(d, const_addr=ca)
                    continue
                if idx != len(addrs) - 1:
                    raise LowerError("动态访存必须位于基本块末尾")
                self.gen_mem_call(d, a + 4)
                return
            if d["kind"] == "amo":
                if idx != len(addrs) - 1:
                    raise LowerError("原子访存必须位于基本块末尾")
                self.gen_atomic_call(d, a + 4)
                return
            self._gen_decoded(a, d, known)
        self.e.set_owner(f"insn:0x{addrs[-1]:08x}")
        if d["kind"] in ("jal", "jalr", "branch"):
            return
        nxt = addrs[-1] + 4
        if nxt in self.words:
            self.set_next(nxt)
        else:
            self.halt()


    # ---------------- stack-offset constant propagation ----------------
    def scan_sp_consts(self) -> set[int]:
        """Propagate sp/s0 along direct control flow.  If values from different
        stack frames conflict, fall back to dynamic addressing.

        Blocks missing from `states` have not been reached yet; `None` means
        reached but the value is unknown.  A callee may restore registers
        dynamically, so no known value is assumed at return points. Return
        newly discovered jump targets that need their own block guards.
        """
        states = {}
        pending = []
        targets = set()

        def merge(addr, state):
            bid = self.block_of(addr)
            if bid is None:
                return
            if bid in states:
                old = states[bid]
                state = tuple(a if a == b else None for a, b in zip(old, state))
                if state == old:
                    return
            states[bid] = state
            pending.append(bid)

        merge(self.entry, (0 if self.kernel_mode else self.sp_init, None))
        self._mem_consts = {}
        unknown_indirect = False
        while pending:
            bid = pending.pop()
            addrs = self.blocks[bid][1]
            # Block-local constant tracking for address generation.  The
            # cross-block state still carries only sp/s0; other registers are
            # tracked inside the block so constant address arithmetic can
            # use the static memory fast path.
            consts = {0: 0}
            if states[bid][0] is not None:
                consts[2] = states[bid][0]
            if states[bid][1] is not None:
                consts[8] = states[bid][1]
            for a in addrs:
                d = self._decode(self.words[a])
                kind, rd = d['kind'], d['rd']
                base = consts.get(d['rs1'])
                if kind in ('load', 'store'):
                    addr = None if base is None else (base + d['imm']) & MASK32
                    width_map = self._LOAD_WIDTH if kind == 'load' else self._STORE_WIDTH
                    width = width_map.get(d['f3'])
                    if addr is not None and width is not None:
                        masks = self.read_masks if kind == 'load' else self.write_masks
                        mapped = True
                        for i in range(width):
                            b = (addr + i) & MASK32
                            if not masks.get(b & ~3, 0) & (0xff << (8 * (b & 3))):
                                mapped = False
                                break
                        # General-register constants that point outside the
                        # mapping (MMIO/unmapped) must use the dynamic service.
                        # sp/s0 invalid accesses keep the historical error path.
                        if not mapped and (self.kernel_mode or d['rs1'] not in (2, 8)):
                            addr = None
                    if addr is not None and width is not None:
                        # A single unaligned access may cross from a nearby
                        # partial word into a distant zero-filled bank. Avoid
                        # literal BF pointer moves to either writable word.
                        first = addr & ~3
                        last = ((addr + width - 1) & MASK32) & ~3
                        if (self.memory_cells.get(first, 0) > self.STATIC_CELL_MAX
                                or (last != first and
                                    self.memory_cells.get(last, 0) > self.STATIC_CELL_MAX)):
                            addr = None
                    self._mem_consts[a] = addr
                if kind == 'system' and d['word'] == 0x00000073:
                    # Both BFSC input and Linux syscalls may replace a0.
                    consts.pop(10, None)
                # Stores and branches encode immediate bits in the rd field.
                if rd == 0 or kind in ('store', 'branch', 'fence'):
                    continue
                value = None
                if kind == 'lui':
                    value = d['imm'] & MASK32
                elif kind == 'auipc':
                    value = (a + d['imm']) & MASK32
                elif kind in ('jal', 'jalr'):
                    value = (a + 4) & MASK32
                elif kind == 'imm':
                    value = self._fold_alu(d, base, d['imm'] & MASK32)
                elif kind == 'reg' and d['f7'] != 1:
                    value = self._fold_alu(d, base, consts.get(d['rs2']))
                if value is None:
                    consts.pop(rd, None)
                else:
                    consts[rd] = value
            state = consts.get(2), consts.get(8)
            if kind in ('jal', 'branch'):
                merge(a + d['imm'], state)
            elif kind == 'jalr':
                # base was read before the link register was updated.
                if base is not None:
                    target = (base + d['imm']) & 0xfffffffe
                    if target in self.words and target not in self.block_ids:
                        # Linked images may have no symbol at this address.
                        # Repartition before propagating across the new edge.
                        targets.add(target)
                    else:
                        merge(target, state)
                elif not (d['rd'] == 0 and d['rs1'] == 1 and d['imm'] == 0):
                    # Indirect jumps such as function pointers may enter any
                    # block.  Do not reuse stack addresses derived only from
                    # direct edges; a standard ret's return point is handled by
                    # the call edges.
                    if not unknown_indirect:
                        unknown_indirect = True
                        for start, _ in self.blocks:
                            merge(start, (None, None))
            if kind not in ('jal', 'jalr'):
                merge(a + 4, state)
            elif rd:
                merge(a + 4, (None, None))
        self.blk_ent_sp = {i: states.get(i, (None, None))[0] for i in range(len(self.blocks))}
        return targets

    def mem_addr_const(self, bid: int, idx_in_block: int) -> int | None:
        """Absolute byte address of instruction idx_in_block in block bid (if sp is known)."""
        return self._mem_consts.get(self.blocks[bid][1][idx_in_block])

    # ---------------- single instruction ----------------
    def set_reg(self, rd: int, value_cell: int) -> None:
        """rd = value_cell (x0 discards the write)."""
        if rd == 0:
            return
        self.e.copy(self.e.reg(rd), value_cell)
        # copy() ends with the head on reg(rd); reposition explicitly so later addi etc. act on the same cell
        self.e.at(0, self.e.reg(rd))

    def set_reg_const(self, rd: int, v: int) -> None:
        if rd == 0:
            return
        self.e.setc(self.e.reg(rd), v)

    @staticmethod
    def _fold_alu(d: dict, a: int | None, b: int | None) -> int | None:
        """Fold an RV32I ALU result, using None for unknown values.

        Target discovery and emission must use the same identities. Even
        with unknown inputs, a result can identify an unlabeled JALR target
        that needs its own block guard. RV32M is handled by the caller.
        """
        f3, f7 = d["f3"], d["f7"]
        if a is None or b is None:
            if d["kind"] == "reg" and d["rs1"] == d["rs2"]:
                if (f3 == 0 and f7 == 0x20) or f3 in (2, 3, 4):
                    return 0  # x - x, x < x, x ^ x
            # These identities also hold if the other register is unknown.
            if f3 == 7 and (a == 0 or b == 0):
                return 0
            if f3 == 6 and (a == MASK32 or b == MASK32):
                return MASK32
            if f3 in (1, 5) and a == 0:
                return 0
            if f3 == 5 and f7 & 0x20 and a == MASK32:
                return MASK32  # Arithmetic right shift preserves -1.
            if f3 == 2 and (a == 0x7fffffff or b == 0x80000000):
                return 0
            if f3 == 3 and (a == MASK32 or b == 0):
                return 0
            return None
        if f3 == 0:
            sub = d["kind"] == "reg" and f7 == 0x20
            return (a - b if sub else a + b) & MASK32
        if f3 == 1:
            return (a << (b & 31)) & MASK32
        if f3 == 2:
            return int(sext(a, 32) < sext(b, 32))
        if f3 == 3:
            return int(a < b)
        if f3 == 4:
            return a ^ b
        if f3 == 5:
            return ((sext(a, 32) if f7 & 0x20 else a) >> (b & 31)) & MASK32
        if f3 == 6:
            return a | b
        return a & b

    def _gen_alu(self, addr: int, d: dict, known: list[int | None]) -> None:
        """Fold constants or use stage1's full-width immediate operations.

        Read both inputs before updating the table because rd can alias
        either source. Every changed constant is materialized in the
        register file so successors need no assumptions about their inputs.
        """
        rd, k, f3 = d["rd"], d["kind"], d["f3"]
        if rd == 0:
            return
        if k == "lui":
            value = d["imm"]
        elif k == "auipc":
            value = (addr + d["imm"]) & MASK32
        elif k == "reg" and d["f7"] == 1:
            # RV32M uses the same funct3 values for different operations.
            known[rd] = None
            self.gen_op_reg(d, addr)
            return
        else:
            src = d["rs1"]
            a = known[src]
            b = d["imm"] & MASK32 if k == "imm" else known[d["rs2"]]
            sub = k == "reg" and f3 == 0 and d["f7"] == 0x20
            value = self._fold_alu(d, a, b)
            if value is None:
                known[rd] = None
                if k == "imm":
                    self.gen_op_imm(d, addr)
                    return
                # ADD, XOR, OR and AND also accept the constant on the
                # left. SUB with a known right operand becomes ADDI -b.
                if b is None and not sub and f3 in (0, 4, 6, 7):
                    src, b = d["rs2"], a
                if b is not None:
                    imm = sext(-b if sub else b, 32)
                    self.gen_op_imm(dict(d, rs1=src, imm=imm), addr)
                else:
                    self.gen_op_reg(d, addr)
                return
        if known[rd] != value:
            self.set_reg_const(rd, value)
            known[rd] = value

    def gen_ins(self, addr: int, word: int) -> None:
        """Emit a standalone instruction with no incoming register facts."""
        self._gen_decoded(addr, decode(word), [0] + [None] * 31)

    def _gen_decoded(self, addr: int, d: dict, known: list[int | None]) -> None:
        e = self.e
        word = d["word"]
        k = d["kind"]
        rd, rs1 = d["rd"], d["rs1"]
        imm = d.get("imm", 0)

        if k in ("lui", "auipc", "imm", "reg"):
            self._gen_alu(addr, d, known)
        elif k == "load":
            self.gen_load(d)
        elif k == "store":
            self.gen_store(d)
        elif k == "branch":
            self.gen_branch(d, addr, known)
        elif k == "jal":
            self.set_reg_const(rd, (addr + 4) & MASK32)
            self.set_next(addr + d["imm"])
        elif k == "jalr":
            # A branch can enter directly at JALR, bypassing an adjacent
            # AUIPC. Only fold a target known within this basic block.
            base = known[rs1]
            if base is not None:
                target = (base + imm) & 0xfffffffe
                if self.block_of(target) is not None:
                    self.set_reg_const(rd, (addr + 4) & MASK32)
                    self.set_next(target)
                    return
            # jalr rd, imm(rs1): target = (x[rs1] + imm) & ~1
            # Warning: compute the target first (using rs1's current value), then
            # write rd -- because rd may be the same register as rs1.
            e.copy(e.T0, e.reg(rs1))
            if imm:
                e.addi(e.T0, imm)
            e.at(0, e.T0)
            e.raw("A1#0xfffffffe")       # target &= ~1 (RV32I rule)
            if rd:
                self.set_reg_const(rd, (addr + 4) & MASK32)   # return address
            self.set_next_dynamic(e.T0)
        elif k == "system":
            self.gen_system(d)
            known[1:] = [None] * 31
        elif k == "amo":
            self.gen_atomic(d, addr + 4)
        elif k == "fence":
            pass
        else:
            self.warnings.append(f"0x{addr:08x}: 未实现的指令 0x{word:08x}")
            raise LowerError(f"0x{addr:08x}: 未实现的 RV32I 指令 0x{word:08x}"
                             f"（kind={k}）")

    def halt(self) -> None:
        """End the program; in Linux mode return status via exit(a0)."""
        if self.linux_syscalls:
            # Returning from the entry point has the same status as exit(a0).
            self.e.setc(self.e.reg(17), 93)
            self.e.setc(self.e.NEXT, self.e.SERVICE_LINUX)
        else:
            self.e.at(0, self.e.RUN)
            self.e.raw("z1")

    def _check_target(self, target_addr: int) -> None:
        if self.block_of(target_addr) is None:
            raise LowerError(f"跳转目标 0x{target_addr:08x} 不在镜像内")

    def set_next(self, target_addr: int) -> None:
        """NEXT = byte address of the target block."""
        self._check_target(target_addr)
        self.e.setc(self.e.NEXT, target_addr)

    def set_next_dynamic(self, cell: int) -> None:
        """NEXT = already computed byte address; dispatch matches block starts."""
        self.e.copy(self.e.NEXT, cell)

    def _partition(self, value: int, pivot: int, flag: int,
                   left: Callable[[], None], right: Callable[[], None],
                   *, byte_shift: int | None = None) -> None:
        """Take one subtree, even when its body updates the dispatch address.

        Nested partitions reuse both flags. The left arm clears the right
        flag *after* its subtree returns. The right arm consumes it before
        recursing. Both flags are therefore zero at each partition exit.
        """
        e = self.e
        e.copy(flag, value)
        if byte_shift is not None:
            # Keep the extraction and test adjacent for stage1 lowering.
            e.raw(f"H1#{byte_shift} A1#255")
        e.raw(f"L1#0x{pivot:08x}")
        # GUARD is scratch during dispatch. Memory services already use it
        # as their enclosing guard, so use the nearby second flag there.
        other = e.GUARD if value == e.NEXT else e.DISP2
        e.setc(other, 1)
        e.flag_open(flag)
        e.zero(flag)
        left()
        e.zero(other)
        e.flag_close(flag)
        e.flag_open(other)
        e.zero(other)
        right()
        e.flag_close(other)

    # ---------------- OP-IMM ----------------
    def gen_op_imm(self, d: dict, addr: int) -> None:
        e = self.e
        rd, rs1, imm, f3, f7 = d["rd"], d["rs1"], d["imm"], d["f3"], d["f7"]
        if rd == 0:
            return
        r = e.reg(rd)
        uimm = imm & MASK32

        def move_if_needed() -> None:
            if rd != rs1:
                e.copy(r, e.reg(rs1))

        if f3 == 0:                                   # ADDI
            if rs1 == 0:
                self.set_reg_const(rd, uimm)
                return
            move_if_needed()
            if uimm:
                e.addi(r, imm)
        elif f3 == 2:                                 # SLTI
            self.gen_slti(d, signed=True)
        elif f3 == 3:                                 # SLTIU
            self.gen_slti(d, signed=False)
        elif f3 == 4:                                 # XORI
            if rs1 == 0:
                self.set_reg_const(rd, uimm)
                return
            if uimm == 0:
                move_if_needed()
            elif uimm == MASK32:
                move_if_needed()
                e.not_(r)
            else:
                move_if_needed()
                e.at(0, r)
                e.raw(f"X1#0x{uimm:08x}")
        elif f3 == 6:                                 # ORI
            if rs1 == 0:
                self.set_reg_const(rd, uimm)
                return
            if uimm == 0:
                move_if_needed()
            elif uimm == MASK32:
                self.set_reg_const(rd, MASK32)
            else:
                move_if_needed()
                e.at(0, r)
                e.raw(f"O1#0x{uimm:08x}")
        elif f3 == 7:                                 # ANDI
            if uimm == MASK32:
                move_if_needed()
            elif uimm == 0 or rs1 == 0:
                e.zero(r)
            else:
                move_if_needed()
                e.at(0, r)
                e.raw(f"A1#0x{uimm:08x}")
        elif f3 == 1:                                 # SLLI
            sh = imm & 31
            if rs1 == 0:
                e.zero(r)
            elif sh == 0:
                move_if_needed()
            else:
                move_if_needed()
                e.shl(r, sh)
        elif f3 == 5:                                 # SRLI / SRAI
            sh = imm & 31
            if rs1 == 0:
                e.zero(r)
            elif sh == 0:
                move_if_needed()
            else:
                move_if_needed()
                (e.sar if (f7 & 0x20) else e.shr)(r, sh)
        else:
            raise LowerError(f"0x{addr:08x}: 未实现的 OP-IMM f3={f3}")

    def gen_slti(self, d: dict, signed: bool) -> None:
        """SLTI / SLTIU: rd = (rs1 < imm) ? 1 : 0."""
        e = self.e
        rd, rs1, imm = d["rd"], d["rs1"], d["imm"]
        if rd == 0:
            return
        uimm = imm & MASK32
        if rs1 == 0:
            if signed:
                v = 1 if imm > 0 else 0
            else:
                v = 1 if uimm else 0
            self.set_reg_const(rd, v)
            return
        r = e.reg(rd)
        if rd != rs1:
            e.copy(r, e.reg(rs1))
        e.at(0, r)
        e.raw(("J" if signed else "L") + f"1#0x{uimm:08x}")

    # ---------------- OP (register-register) ----------------
    def gen_op_reg(self, d: dict, addr: int) -> None:
        """Register-register operations.

        ## Warning: register aliasing (a critical bug hit in this project)
        `rd` may be the same register as `rs2`, e.g. `add x6, x10, x6`.
        If we write `rd = rs1` first and then do `rd += rs2`, `rs2` has already
        been overwritten, so the result becomes `rs1 + rs1` -- observed as MD5
        going wrong on its very first `add`, with `x6 = 2`.

        Correct approach: **copy rs2 to a scratch cell first**, then write rd,
        and finally operate using the scratch cell.
        """
        e = self.e
        rd, rs1, rs2, f3, f7 = d["rd"], d["rs1"], d["rs2"], d["f3"], d["f7"]
        if rd == 0:
            return
        r = e.reg(rd)
        a = e.reg(rs1)
        b = e.reg(rs2)
        if f7 == 1:                                   # M extension
            self.gen_m_op(rd, rs1, rs2, f3)
            return
        if f3 == 0 and f7 == 0x20:                    # SUB
            if rs2 == 0:
                if rd != rs1:
                    e.copy(r, a)
                return
            if rs1 == 0:
                if rd != rs2:
                    e.copy(r, b)
                e.not_(r)
                e.addi(r, 1)
                return
            if rd == rs1:
                if rs1 == rs2:
                    e.zero(r)
                else:
                    e.sub_from(r, b)
                return
            if rd == rs2:
                e.copy(e.T0, b)
                e.copy(r, a)
                e.sub_from(r, e.T0)
                e.zero(e.T0)
                return
            e.copy(r, a)
            e.sub_from(r, b)
            return
        if f3 in (4, 6, 7):                           # XOR / OR / AND
            op = {4: e.xor_to, 6: e.or_to, 7: e.and_to}[f3]
            if rs1 == rs2:
                if f3 == 4:
                    e.zero(r)
                elif rd != rs1:
                    e.copy(r, a)
                return
            if rs2 == 0:
                if f3 == 7:
                    e.zero(r)
                elif rd != rs1:
                    e.copy(r, a)
                return
            if rs1 == 0:
                if f3 == 7:
                    e.zero(r)
                elif rd != rs2:
                    e.copy(r, b)
                return
            if rd == rs1:
                op(r, b)
                return
            if rd == rs2:
                op(r, a)
                return
            e.copy(r, a)
            op(r, b)
            return
        if f3 == 0:                                   # ADD
            if rs2 == 0:
                if rd != rs1:
                    e.copy(r, a)
                return
            if rs1 == 0:
                if rd != rs2:
                    e.copy(r, b)
                return
            if rd == rs1:
                if rs1 == rs2:
                    e.shl(r, 1)
                else:
                    e.add_to(r, b)
                return
            if rd == rs2:
                e.add_to(r, a)
                return
            e.copy(r, a)
            e.add_to(r, b)
            return
        if f3 == 2:                                   # SLT (signed)
            self.gen_slt_var(d, signed=True)
        elif f3 == 3:                                 # SLTU (unsigned)
            self.gen_slt_var(d, signed=False)
        elif f3 == 1:                                 # SLL
            self.gen_shift_var(d, left=True, arith=False)
        elif f3 == 5:
            self.gen_shift_var(d, left=False, arith=bool(f7 & 0x20))
        else:
            raise LowerError(f"0x{addr:08x}: 未实现的 OP f3={f3}")

    def gen_m_op(self, rd: int, rs1: int, rs2: int, f3: int) -> None:
        """RV32M; support every register alias pattern and keep temporaries near the register file."""
        e = self.e
        r = e.reg(rd)
        a, b = e.reg(rs1), e.reg(rs2)
        t0, t1 = e.T0, e.T1
        sa, sb, flag, nonzero, adjust = e.T2, e.T3, e.T4, e.T5, e.T6

        def negate(cell: int) -> None:
            e.not_(cell)
            e.addi(cell, 1)

        def if_negative(src: int, dst: int) -> None:
            e.copy(flag, src)
            e.at(0, flag)
            e.raw("J1#0")
            e.flag_open(flag)
            e.zero(flag)
            negate(dst)
            e.flag_close(flag)

        if f3 == 0:                                   # MUL
            if rs1 == rs2 == rd:
                e.copy(t0, r)
                e.at(0, r)
                e.raw(f"*1@{t0}")
                e.zero(t0)
            elif rd == rs1:
                e.at(0, r)
                e.raw(f"*1@{b}")
            elif rd == rs2:
                e.at(0, r)
                e.raw(f"*1@{a}")
            else:
                e.copy(r, a)
                e.at(0, r)
                e.raw(f"*1@{b}")
            return
        if f3 == 3:                                   # MULHU
            if rs1 == rs2 == rd:
                e.copy(t0, r)
                e.at(0, r)
                e.raw(f"u1@{t0}")
                e.zero(t0)
            elif rd == rs1:
                e.at(0, r)
                e.raw(f"u1@{b}")
            elif rd == rs2:
                e.at(0, r)
                e.raw(f"u1@{a}")
            else:
                e.copy(r, a)
                e.at(0, r)
                e.raw(f"u1@{b}")
            return
        if f3 in (1, 2):                              # MULH / MULHSU
            e.copy(t0, a)
            e.copy(t1, b)
            e.copy(r, t0)
            e.at(0, r)
            e.raw(f"u1@{t1}")
            # Signed high = unsigned high minus the opposite operand for
            # each signed input whose sign bit is set.
            for src, other in ((t0, t1), (t1, t0))[:(2 if f3 == 1 else 1)]:
                e.copy(flag, src)
                e.at(0, flag)
                e.raw("J1#0")
                e.flag_open(flag)
                e.zero(flag)
                e.sub_from(r, other)
                e.flag_close(flag)
            return
        if f3 in (4, 5, 6, 7):
            signed = f3 in (4, 6)
            remainder = f3 in (6, 7)
            e.copy(t0, a)
            e.copy(t1, b)
            if signed:
                for dst, sign in ((t0, sa), (t1, sb)):
                    e.copy(sign, dst)
                    e.at(0, sign)
                    e.raw("J1#0")
                    if_negative(dst, dst)
            e.copy(r, t0)
            e.at(0, r)
            e.raw(f"{'e' if remainder else 'd'}1@{t1}")
            if signed:
                if remainder:
                    e.copy(adjust, sa)
                else:
                    # Division by zero returns all ones regardless of signs.
                    e.copy(flag, sa)
                    e.xor_to(flag, sb)
                    e.is_nonzero(nonzero, t1)
                    e.zero(adjust)
                    e.flag_open(nonzero)
                    e.zero(nonzero)
                    e.copy(adjust, flag)
                    e.flag_close(nonzero)
                e.flag_open(adjust)
                e.zero(adjust)
                negate(r)
                e.flag_close(adjust)
            return
        raise LowerError(f"非法 M 指令 f3={f3}")

    # ---------------- LOAD / STORE ----------------
    _LOAD_WIDTH = {0: 1, 1: 2, 2: 4, 4: 1, 5: 2}
    _STORE_WIDTH = {0: 1, 1: 2, 2: 4}

    def _check_static_access(self, addr: int, width: int, store: bool) -> None:
        """Every byte of a static address must belong to the corresponding mapping."""
        masks = self.write_masks if store else self.read_masks
        for i in range(width):
            a = (addr + i) & MASK32
            if not masks.get(a & ~3, 0) & (0xff << (8 * (a & 3))):
                op = "写" if store else "读"
                raise LowerError(f"{op}地址 0x{a:08x} 不在可访问的映射中")

    def _static_word(self, dst: int, addr: int) -> None:
        """Read the aligned word at a known address."""
        if addr in self.memory_cells:
            self.e.copy(dst, self.memory_cells[addr])
        else:
            self.e.setc(dst, self.rom.get(addr, 0))

    def gen_load(self, d: dict, const_addr: int | None = None) -> None:
        """Fast path for known addresses; runtime addresses are handled by the shared memory service."""
        if const_addr is None:
            raise LowerError("动态读取必须通过访存服务")
        f3, rd = d["f3"], d["rd"]
        if f3 not in self._LOAD_WIDTH:
            raise LowerError(f"非法 load f3={f3}")
        width = self._LOAD_WIDTH[f3]
        self._check_static_access(const_addr, width, False)
        if rd == 0:
            return
        e = self.e
        res = e.reg(rd)
        if (const_addr & 3) + width <= 4:
            self._static_word(res, const_addr & ~3)
            if const_addr & 3:
                e.shr(res, (const_addr & 3) * 8)
            if width < 4:
                e.at(0, res)
                e.raw(f"A1#0x{(1 << (width * 8)) - 1:08x}")
            if f3 == 0:
                self._sign_extend(res, 0x80, 0xffffff00)
            elif f3 == 1:
                self._sign_extend(res, 0x8000, 0xffff0000)
            return
        e.zero(res)
        part = e.T0
        done = 0
        while done < width:
            addr = (const_addr + done) & MASK32
            lane = addr & 3
            count = min(4 - lane, width - done)
            self._static_word(part, addr & ~3)
            if lane:
                e.shr(part, lane * 8)
            if count < 4:
                e.at(0, part)
                e.raw(f"A1#0x{(1 << (count * 8)) - 1:08x}")
            if done:
                e.shl(part, done * 8)
            e.add_to(res, part)  # the two parts occupy disjoint bytes
            done += count
        if f3 == 0:
            self._sign_extend(res, 0x80, 0xffffff00)
        elif f3 == 1:
            self._sign_extend(res, 0x8000, 0xffff0000)

    def _sign_extend(self, cell: int, sign_bit: int, mask: int) -> None:
        """If the sign bit is 1, fill the high bits."""
        e = self.e
        c = e.T4
        e.copy(c, cell)
        e.at(0, c)
        e.raw(f"L1#0x{sign_bit:08x}")
        e.at(0, c)
        e.raw("X1#0x00000001")
        e.flag_open(c)
        e.zero(c)
        e.at(0, cell)
        e.raw(f"a1#0x{mask:08x}")  # high bits were originally zero
        e.flag_close(c)
        e.zero(c)

    def gen_store(self, d: dict, const_addr: int | None = None) -> None:
        """Store to a known address; supports byte, halfword and word accesses that span words."""
        if const_addr is None:
            raise LowerError("动态写入必须通过访存服务")
        f3 = d["f3"]
        if f3 not in self._STORE_WIDTH:
            raise LowerError(f"非法 store f3={f3}")
        width = self._STORE_WIDTH[f3]
        self._check_static_access(const_addr, width, True)
        e = self.e
        src = e.reg(d["rs2"])
        if width == 4 and (const_addr & 3) == 0:
            cell = self.memory_cells[const_addr]
            if d["rs2"] == 0:
                e.zero(cell)
            else:
                e.write(cell, src)
            return
        value, part, old = e.T0, e.T1, e.T2
        if d["rs2"] == 0:
            e.zero(value)
        else:
            e.copy(value, src)
        done = 0
        while done < width:
            addr = (const_addr + done) & MASK32
            lane = addr & 3
            count = min(4 - lane, width - done)
            cell = self.memory_cells[addr & ~3]
            if count == 4:
                e.write(cell, value)
            else:
                mask = ((1 << (count * 8)) - 1) << (lane * 8)
                e.copy(part, value)
                if done:
                    e.shr(part, done * 8)
                e.at(0, part)
                e.raw(f"A1#0x{(1 << (count * 8)) - 1:08x}")
                if lane:
                    e.shl(part, lane * 8)
                e.copy(old, cell)
                e.at(0, old)
                e.raw(f"A1#0x{(~mask) & MASK32:08x}")
                e.add_to(part, old)  # the mask guarantees the two parts do not overlap
                e.write(cell, part)
            done += count
        e.zero(value)

    def gen_mem_call(self, d: dict, fallthrough: int) -> None:
        """Save memory-access arguments and jump to the shared service; resume at the next block afterwards."""
        e = self.e
        store = d["kind"] == "store"
        widths = self._STORE_WIDTH if store else self._LOAD_WIDTH
        f3 = d["f3"]
        if f3 not in widths:
            raise LowerError(f"非法访存 f3={f3}")
        e.copy(e.MEM_ADDR, e.reg(d["rs1"]))
        e.addi(e.MEM_ADDR, d["imm"])
        if store:
            self._store_widths.add(widths[f3])
            e.copy(e.MEM_VALUE, e.reg(d["rs2"]))
        else:
            self._load_widths.add(widths[f3])
            e.setc(e.MEM_RD, d["rd"])
            e.setc(e.MEM_KIND, f3)
        e.setc(e.MEM_COUNT, widths[f3])
        resume = fallthrough if self.block_of(fallthrough) is not None else e.SERVICE_END
        e.setc(e.MEM_RETURN, resume)
        e.setc(e.NEXT, e.SERVICE_STORE if store else e.SERVICE_LOAD)

    def gen_atomic_call(self, d: dict, fallthrough: int) -> None:
        """Save RV32A arguments and jump to the shared atomic service."""
        e = self.e
        funct5 = d["funct5"]
        if funct5 not in (0x00, 0x01, 0x02, 0x03, 0x04, 0x08, 0x0C):
            raise LowerError(f"未实现的原子指令 funct5=0x{funct5:02x}")
        e.copy(e.MEM_ADDR, e.reg(d["rs1"]))
        if funct5 == 0x02:                       # lr.w has no rs2 operand
            e.zero(e.MEM_VALUE)
        else:
            e.copy(e.MEM_VALUE, e.reg(d["rs2"]))
        e.setc(e.MEM_RD, d["rd"])
        e.setc(e.MEM_KIND, funct5)
        e.setc(e.MEM_COUNT, 4)
        resume = fallthrough if self.block_of(fallthrough) is not None else e.SERVICE_END
        e.setc(e.MEM_RETURN, resume)
        e.setc(e.NEXT, e.SERVICE_ATOMIC)

    def _bank_set(self, mode: str):
        """Build (and cache) contiguous full-word banks plus partial-mask fallback words.

        Modes:
          read         normal reads (RAM + writable image + ROM)
          sys_read     syscall buffer reads (executable code words excluded)
          write        writes / writable-only read-modify-write
          write_check  syscall write-permission validation
        """
        cached = self._bank_cache.get(mode)
        if cached is not None:
            return cached
        if mode == "read":
            masks, cells = self.read_masks, self.read_cells
        elif mode == "sys_read":
            masks, cells = self.syscall_read_masks, self.read_cells
        elif mode == "write":
            masks, cells = self.write_masks, self.memory_cells
        elif mode == "write_check":
            masks, cells = self.write_masks, self.read_cells
        else:
            raise LowerError(f"未知的内存映射模式 {mode}")
        banks: list[MemoryBank] = []
        fallback: list[int] = []
        # A deferred range has one address here, regardless of its length.
        explicit = masks.explicit if isinstance(masks, _SparseWords) else masks
        for addr in sorted(chain(explicit, self._zero_banks)):
            cell = cells.get(addr)
            word = addr >> 2
            if masks[addr] == MASK32 and cell is not None:
                span = self._zero_banks.get(addr)
                count = span.nwords if span else 1
                # Merged banks must still satisfy the stage1 % base limit.
                if (banks and banks[-1].nwords + count <= self.MEM_BANK_WORDS
                        and (banks[-1].base_cell >= 65536 or banks[-1].nwords + count <= 65536)
                        and banks[-1].start_word + banks[-1].nwords == word
                        and banks[-1].base_cell + banks[-1].nwords == cell):
                    banks[-1].nwords += count
                else:
                    banks.append(MemoryBank(word, cell, count))
            else:
                fallback.append(addr)
        result = (banks, fallback, masks, cells)
        self._bank_cache[mode] = result
        return result

    def _select_mapped_word(self, store: bool, writable_only: bool = False,
                            check: str | None = None,
                            syscall_data: bool = False) -> None:
        """Select a mapped word for MEM_ADDR; unmapped reads yield zero and writes are ignored.

        Fully mapped contiguous runs are grouped into ``MemoryBank`` objects and
        accessed with stage1's indirect ``fN@base`` / ``FN@base`` (or the 24-bit
        ``%`` form for banks over 65536 words): the runtime offset stays below
        ``MEM_BANK_WORDS``.  Only partial-mask boundary words (and unmapped
        holes) fall back to a small per-address selection tree.
        """
        e = self.e
        e.copy(e.MEM_WINDEX, e.MEM_ADDR)
        e.shr(e.MEM_WINDEX, 2)
        if not store:
            e.zero(e.MEM_WORD)
        if check == "write":
            mode = "write_check"
        elif syscall_data:
            mode = "sys_read"
        elif store or writable_only:
            mode = "write"
        else:
            mode = "read"
        banks, fallback, masks, cells = self._bank_set(mode)
        valid = self.SC_VALID

        def emit_bank_leaf(bank: MemoryBank) -> None:
            # idx = word_address - bank.start_word; valid iff idx < bank.nwords
            # (unsigned subtraction also rejects addresses below the bank).
            e.copy(e.MEM_INDEX, e.MEM_WINDEX)
            if bank.start_word:
                e.addi(e.MEM_INDEX, -bank.start_word)
            e.copy(e.MEM_RFLAG, e.MEM_INDEX)
            e.at(0, e.MEM_RFLAG)
            e.raw(f"L1#0x{bank.nwords:08x}")
            e.flag_open(e.MEM_RFLAG)
            e.zero(e.MEM_RFLAG)
            if check:
                e.setc(valid, 1)
            form = "%" if bank.nwords > 65536 else "@"
            if store:
                e.copy(e.MEM_INDEX_OP, e.MEM_WORD)
                e.at(0, e.MEM_INDEX)
                e.raw(f"F1{form}{bank.base_cell}")
            else:
                e.at(0, e.MEM_INDEX)
                e.raw(f"f1{form}{bank.base_cell}")
                e.copy(e.MEM_WORD, e.MEM_INDEX_OP)
            e.flag_close(e.MEM_RFLAG)

        def emit_banks(lo: int, hi: int) -> None:
            if lo == hi:
                return
            if hi - lo == 1:
                emit_bank_leaf(banks[lo])
                return
            mid = (lo + hi) // 2
            self._partition(e.MEM_WINDEX, banks[mid].start_word, e.MEM_BFLAG,
                            lambda: emit_banks(lo, mid),
                            lambda: emit_banks(mid, hi))

        def emit_leaf(addr: int) -> None:
            e.eq_const(e.MEM_WINDEX, addr >> 2, e.MEM_RFLAG, e.T5)
            e.flag_open(e.MEM_RFLAG)
            e.zero(e.MEM_RFLAG)
            if check:
                mask = masks[addr]
                if mask == MASK32:
                    e.setc(valid, 1)
                else:
                    for lane in range(4):
                        if mask & (0xff << (8 * lane)):
                            e.copy(e.T6, e.MEM_ADDR)
                            e.at(0, e.T6)
                            e.raw(f"A1#3 X1#{lane} L1#1")
                            e.flag_open(e.T6)
                            e.zero(e.T6)
                            e.setc(valid, 1)
                            e.flag_close(e.T6)
            # A partial word can follow a multi-MiB bank. Keep the
            # read/modify/write local by indexing that single word at 0.
            cell = self.memory_cells.get(addr)
            far = cell is not None and cell > self.STATIC_CELL_MAX
            if far:
                e.zero(e.MEM_INDEX)
                e.raw(f"f1@{cell}")
                cell = e.MEM_INDEX_OP
            if store:
                mask = self.write_masks[addr]
                if mask == MASK32:
                    e.write(cell, e.MEM_WORD)
                else:
                    e.copy(e.MEM_TMP, e.MEM_WORD)
                    e.at(0, e.MEM_TMP)
                    e.raw(f"A1#0x{mask:08x}")
                    e.at(0, cell)
                    e.raw(f"A1#0x{(~mask) & MASK32:08x}")
                    e.add_to(cell, e.MEM_TMP)
                if far:
                    e.at(0, e.MEM_INDEX)
                    e.raw(f"F1@{self.memory_cells[addr]}")
            elif cell is not None:
                e.copy(e.MEM_WORD, cell)
            else:
                e.setc(e.MEM_WORD, self.rom[addr])
            e.flag_close(e.MEM_RFLAG)

        def emit_fallback(lo: int, hi: int) -> None:
            if lo == hi:
                return
            if hi - lo == 1:
                emit_leaf(fallback[lo])
                return
            mid = (lo + hi) // 2
            self._partition(e.MEM_WINDEX, fallback[mid] >> 2, e.MEM_BFLAG,
                            lambda: emit_fallback(lo, mid),
                            lambda: emit_fallback(mid, hi))

        emit_banks(0, len(banks))
        emit_fallback(0, len(fallback))
        if self.kernel_mode:
            self._gen_mmio_hook(store)

    def _gen_mmio_hook(self, store: bool) -> None:
        """Emulate the small CLINT/8250 register window needed by the kernel."""
        e = self.e

        def on(addr: int, body) -> None:
            e.eq_const(e.MEM_ADDR, addr, e.T0, e.T5)
            e.flag_open(e.T0)
            e.zero(e.T0)
            body()
            e.flag_close(e.T0)

        if store:
            def uart_tx() -> None:
                e.copy(e.T1, e.MEM_WORD)
                e.at(0, e.T1)
                e.raw("A1#0x000000ff")
                e.at(0, e.T1)
                e.raw(".1")
            on(0x10000000, uart_tx)
            on(0x02004000, lambda: e.copy(e.MTIMECMP_LO, e.MEM_WORD))
            on(0x02004004, lambda: e.copy(e.MTIMECMP_HI, e.MEM_WORD))
        else:
            on(0x10000005, lambda: e.setc(e.MEM_WORD, 0x60))
            on(0x0200BFF8, lambda: e.copy(e.MEM_WORD, e.MTIME_LO))
            on(0x0200BFFC, lambda: e.copy(e.MEM_WORD, e.MTIME_HI))
            on(0x02004000, lambda: e.copy(e.MEM_WORD, e.MTIMECMP_LO))
            on(0x02004004, lambda: e.copy(e.MEM_WORD, e.MTIMECMP_HI))

    def _shift_mem_lanes(self, cell: int) -> None:
        """Shift the addressed byte to the low lane of a loaded word."""
        e = self.e
        e.copy(e.T8, e.MEM_ADDR)
        e.at(0, e.T8)
        e.raw("A1#0x00000003")
        for lane in range(1, 4):
            e.eq_const(e.T8, lane, e.T4, e.T5)
            e.flag_open(e.T4)
            e.zero(e.T4)
            e.shr(cell, lane * 8)
            e.flag_close(e.T4)

    def gen_mem_service_guard(self, store: bool) -> None:
        e = self.e
        service = e.SERVICE_STORE if store else e.SERVICE_LOAD
        e.eq_const(e.NEXT, service, e.GUARD, e.T5)
        e.flag_open(e.GUARD)
        e.zero(e.GUARD)
        if store:
            self._gen_mem_write_service()
        else:
            self._gen_mem_read_service()
        e.copy(e.NEXT, e.MEM_RETURN)
        e.eq_const(e.MEM_RETURN, e.SERVICE_END, e.MEM_RFLAG, e.T5)
        e.flag_open(e.MEM_RFLAG)
        e.zero(e.MEM_RFLAG)
        self.halt()
        e.flag_close(e.MEM_RFLAG)
        e.flag_close(e.GUARD)
        e.at(0, e.RUN)

    def _mark_single_word(self, width: int) -> None:
        """If MEM_COUNT matches width, set MEM_MASK iff the lanes fit in one word.

        The caller starts with a zero flag and can test several widths.
        Other widths leave the flag unchanged. T7 is consumed here.
        """
        e = self.e
        e.eq_const(e.MEM_COUNT, width, e.T7, e.T5)
        e.flag_open(e.T7)
        e.zero(e.T7)
        e.copy(e.MEM_MASK, e.MEM_ADDR)
        e.raw(f"A1#3 L1#{5 - width}")
        e.flag_close(e.T7)

    def _gen_mem_read_service(self) -> None:
        """Read an aligned word or contained halfword once, else assemble bytes."""
        e = self.e
        e.zero(e.MEM_VALUE)
        # A single selection starts at the original address. The byte loop
        # starts at the most significant byte and works back to the first.
        e.zero(e.MEM_MASK)
        halfwords = 2 in self._load_widths and not self.kernel_mode
        if halfwords:  # Preserve individual device byte reads in kernel mode.
            self._mark_single_word(2)
        if 4 in self._load_widths:
            self._mark_single_word(4)
        e.eq_const(e.MEM_MASK, 0, e.T7, e.T5)
        e.flag_open(e.T7)
        e.zero(e.T7)
        e.copy(e.T8, e.MEM_COUNT)
        e.addi(e.T8, -1)
        e.add_to(e.MEM_ADDR, e.T8)
        e.flag_close(e.T7)
        e.flag_open(e.MEM_COUNT)
        self._select_mapped_word(False)
        e.setc(e.T7, 1)
        e.flag_open(e.MEM_MASK)
        e.zero(e.MEM_MASK)
        e.copy(e.MEM_VALUE, e.MEM_WORD)
        if halfwords:
            e.eq_const(e.MEM_COUNT, 2, e.T7, e.T5)
            e.flag_open(e.T7)
            e.zero(e.T7)
            self._shift_mem_lanes(e.MEM_VALUE)
            e.at(0, e.MEM_VALUE)
            e.raw("A1#0xffff")
            e.flag_close(e.T7)
        e.setc(e.MEM_COUNT, 1)
        e.zero(e.T7)
        e.flag_close(e.MEM_MASK)
        e.flag_open(e.T7)
        e.zero(e.T7)
        self._shift_mem_lanes(e.MEM_WORD)
        e.at(0, e.MEM_WORD)
        e.raw("A1#0x000000ff")
        e.shl(e.MEM_VALUE, 8)
        e.add_to(e.MEM_VALUE, e.MEM_WORD)
        e.addi(e.MEM_ADDR, -1)
        e.flag_close(e.T7)
        e.addi(e.MEM_COUNT, -1)
        e.flag_close(e.MEM_COUNT)
        for kind, bit, mask in ((0, 0x80, 0xffffff00), (1, 0x8000, 0xffff0000)):
            if self._LOAD_WIDTH[kind] not in self._load_widths:
                continue
            e.eq_const(e.MEM_KIND, kind, e.T4, e.T5)
            e.flag_open(e.T4)
            e.zero(e.T4)
            self._sign_extend(e.MEM_VALUE, bit, mask)
            e.flag_close(e.T4)
        self._write_rd_tree(e.MEM_VALUE)

    def _merge_mem_lanes(self, width: int) -> None:
        """Replace one or two bytes of MEM_WORD with low bytes of MEM_VALUE.

        The caller guarantees that the slice fits. Clear the affected lanes
        with constant masks so the shifted part can be added without carry.
        """
        e = self.e
        e.copy(e.MEM_BYTE, e.MEM_VALUE)
        mask = (1 << (8 * width)) - 1
        e.raw(f"A1#0x{mask:08x}")
        e.copy(e.T8, e.MEM_ADDR)
        e.raw("A1#3")
        for lane in range(5 - width):
            e.eq_const(e.T8, lane, e.T4, e.T5)
            e.flag_open(e.T4)
            e.zero(e.T4)
            if lane:
                e.shl(e.MEM_BYTE, 8 * lane)
            e.at(0, e.MEM_WORD)
            e.raw(f"A1#0x{MASK32 ^ (mask << (8 * lane)):08x}")
            e.flag_close(e.T4)
        e.add_to(e.MEM_WORD, e.MEM_BYTE)

    def _gen_mem_write_part(self, *, byte_only: bool) -> None:
        """Write one byte, or finish the last two bytes with one read/modify/write.

        Only the store service owns MEM_COUNT. System calls write individual
        bytes, as do device accesses whose order and side effects matter.
        """
        e = self.e
        self._select_mapped_word(False, writable_only=True)
        if byte_only:
            self._merge_mem_lanes(1)
        else:
            e.zero(e.MEM_MASK)
            self._mark_single_word(2)
            e.setc(e.T7, 1)
            e.flag_open(e.MEM_MASK)
            e.zero(e.MEM_MASK)
            e.zero(e.T7)
            self._merge_mem_lanes(2)
            # The caller decrements the count once after the write.
            e.setc(e.MEM_COUNT, 1)
            e.flag_close(e.MEM_MASK)
            e.flag_open(e.T7)
            e.zero(e.T7)
            self._merge_mem_lanes(1)
            e.flag_close(e.T7)
        self._select_mapped_word(True)

    def _gen_mem_write_service(self) -> None:
        """Write low bytes from low address to high address, preserving other bits of each word."""
        e = self.e
        if self._store_widths == {1}:
            self._gen_mem_write_part(byte_only=True)
            return
        # Fast path: aligned 4-byte store writes the whole word in one access.
        e.zero(e.T4)
        e.eq_const(e.MEM_COUNT, 4, e.T7, e.T5)
        e.flag_open(e.T7)
        e.zero(e.T7)
        e.copy(e.T4, e.MEM_ADDR)
        e.at(0, e.T4)
        e.raw("A1#3 L1#1")
        e.flag_close(e.T7)
        e.copy(e.T6, e.T4)
        self.invert_flag(e.T6)
        e.flag_open(e.T4)
        e.zero(e.T4)
        e.copy(e.MEM_WORD, e.MEM_VALUE)
        self._select_mapped_word(True)
        e.flag_close(e.T4)
        e.flag_open(e.T6)
        e.zero(e.T6)
        e.flag_open(e.MEM_COUNT)
        self._gen_mem_write_part(byte_only=self.kernel_mode or 2 not in self._store_widths)
        e.shr(e.MEM_VALUE, 8)
        e.addi(e.MEM_ADDR, 1)
        e.addi(e.MEM_COUNT, -1)
        e.flag_close(e.MEM_COUNT)
        e.flag_close(e.T6)

    def _write_rd_tree(self, value_cell: int) -> None:
        """Write value_cell to the register selected by MEM_RD (x0 is discarded)."""
        e = self.e

        def emit(lo: int, hi: int) -> None:
            if hi - lo == 1:
                # MEM_RD comes from the instruction's five-bit rd field.
                if lo:
                    e.copy(e.reg(lo), value_cell)
                return
            mid = (lo + hi) // 2
            self._partition(e.MEM_RD, mid, e.MEM_BFLAG,
                            lambda: emit(lo, mid), lambda: emit(mid, hi), byte_shift=0)

        emit(0, 32)

    def gen_atomic_service_guard(self) -> None:
        e = self.e
        service = e.SERVICE_ATOMIC
        e.eq_const(e.NEXT, service, e.GUARD, e.T5)
        e.flag_open(e.GUARD)
        e.zero(e.GUARD)
        self._gen_atomic_service()
        e.copy(e.NEXT, e.MEM_RETURN)
        e.eq_const(e.MEM_RETURN, e.SERVICE_END, e.MEM_RFLAG, e.T5)
        e.flag_open(e.MEM_RFLAG)
        e.zero(e.MEM_RFLAG)
        self.halt()
        e.flag_close(e.MEM_RFLAG)
        e.flag_close(e.GUARD)
        e.at(0, e.RUN)

    def _gen_atomic_service(self) -> None:
        """Single-hart RV32A word operations (lr/sc, swap, add, xor, and, or)."""
        e = self.e
        e.copy(e.MEM_WINDEX, e.MEM_ADDR)
        e.shr(e.MEM_WINDEX, 2)
        e.zero(e.MEM_WORD)
        self._select_mapped_word(False)
        e.copy(e.ATOM_OLD, e.MEM_WORD)
        e.copy(e.ATOM_OP, e.MEM_KIND)
        e.zero(e.ATOM_TMP2)

        def handle(op: int, body) -> None:
            e.eq_const(e.ATOM_OP, op, e.T4, e.T5)
            e.flag_open(e.T4)
            e.zero(e.T4)
            body()
            e.flag_close(e.T4)

        def do_lr() -> None:
            e.copy(e.ATOM_RSV_ADDR, e.MEM_ADDR)
            e.setc(e.ATOM_RSV_VALID, 1)
            e.copy(e.ATOM_TMP, e.ATOM_OLD)

        def do_sc() -> None:
            e.copy(e.ATOM_TMP, e.ATOM_RSV_ADDR)
            e.xor_to(e.ATOM_TMP, e.MEM_ADDR)
            e.is_zero(e.ATOM_TMP2, e.ATOM_TMP)
            e.and_to(e.ATOM_TMP2, e.ATOM_RSV_VALID)
            e.zero(e.ATOM_RSV_VALID)
            e.setc(e.ATOM_TMP, 1)
            e.flag_open(e.ATOM_TMP2)
            e.zero(e.ATOM_TMP2)
            e.copy(e.MEM_WORD, e.MEM_VALUE)
            self._select_mapped_word(True)
            e.setc(e.ATOM_TMP, 0)
            e.flag_close(e.ATOM_TMP2)

        def do_rmw(op: str) -> None:
            if op == "swap":
                e.copy(e.ATOM_NEW, e.MEM_VALUE)
            else:
                e.copy(e.ATOM_NEW, e.ATOM_OLD)
                if op == "add":
                    e.add_to(e.ATOM_NEW, e.MEM_VALUE)
                elif op == "xor":
                    e.xor_to(e.ATOM_NEW, e.MEM_VALUE)
                elif op == "and":
                    e.and_to(e.ATOM_NEW, e.MEM_VALUE)
                elif op == "or":
                    e.or_to(e.ATOM_NEW, e.MEM_VALUE)
            e.setc(e.ATOM_TMP2, 1)

        handle(0x02, do_lr)
        handle(0x03, do_sc)
        handle(0x01, lambda: do_rmw("swap"))
        handle(0x00, lambda: do_rmw("add"))
        handle(0x04, lambda: do_rmw("xor"))
        handle(0x0C, lambda: do_rmw("and"))
        handle(0x08, lambda: do_rmw("or"))
        # All read-modify-write operations share one bank-store expansion;
        # duplicating it inside each op branch multiplies the huge indexed
        # walk source by the number of RMW opcodes.
        e.flag_open(e.ATOM_TMP2)
        e.zero(e.ATOM_TMP2)
        e.copy(e.MEM_WORD, e.ATOM_NEW)
        self._select_mapped_word(True)
        e.copy(e.ATOM_TMP, e.ATOM_OLD)
        e.flag_close(e.ATOM_TMP2)
        self._write_rd_tree(e.ATOM_TMP)

    # ---------------- branches ----------------
    def gen_branch(self, d: dict, addr: int, known: list[int | None] | None = None) -> None:
        """Emit a positive comparison and choose which successor it selects.

        BEQ, BLT and BLTU select the target on true. Their complements swap
        the two NEXT assignments, avoiding a second test of the boolean.
        With a constant on the left, k < x becomes !(x < k + 1) unless k
        is already the largest value of the comparison's signedness.
        """
        e = self.e
        f3, rs1, rs2, imm = d["f3"], d["rs1"], d["rs2"], d["imm"]
        if f3 not in (0, 1, 4, 5, 6, 7):
            raise LowerError(f"0x{addr:08x}: 条件分支 f3={f3} 尚未实现")
        taken = addr + imm
        fall = addr + 4
        cond = e.T1
        yes, no = (fall, taken) if f3 & 1 else (taken, fall)
        eq, signed = f3 in (0, 1), f3 in (4, 5)
        if rs1 == rs2:
            self.set_next(yes if eq else no)
            return
        if known is None:
            known = [0] + [None] * 31
        a, b = known[rs1], known[rs2]
        if a is not None and b is not None:
            if signed:
                a, b = sext(a, 32), sext(b, 32)
            result = a == b if eq else a < b
            self._check_target(no if result else yes)
            self.set_next(yes if result else no)
            return
        if eq:
            if b is not None:
                e.eq_const(e.reg(rs1), b, cond, e.T5)
            elif a is not None:
                e.eq_const(e.reg(rs2), a, cond, e.T5)
            else:
                e.copy(cond, e.reg(rs1))
                e.sub_from(cond, e.reg(rs2))
                e.is_zero(cond, cond)
        elif a is None and b is None:
            self.cmp_reg_into(cond, rs1, rs2, signed)
        else:
            if a == (0x7fffffff if signed else MASK32) or b == (0x80000000 if signed else 0):
                self._check_target(yes)
                self.set_next(no)
                return
            src, pivot = rs1, b
            if a is not None:
                src, pivot = rs2, (a + 1) & MASK32
                yes, no = no, yes
            e.copy(cond, e.reg(src))
            e.raw(("J" if signed else "L") + f"1#0x{pivot:08x}")
        self.set_next(no)
        e.flag_open(cond)
        e.zero(cond)
        self.set_next(yes)
        e.flag_close(cond)

    def cmp_reg_into(self, dst: int, rs1: int, rs2: int, signed: bool) -> None:
        """dst = (x[rs1] < x[rs2]) ? 1 : 0 (runtime, 32-bit).

        stage1's `s` / `t` instructions mean `C = (C < O) ? 1 : 0`, where O is
        given by the `@k` absolute index and **O is preserved**.  So:
            copy rs1 into dst, position the head on dst, execute `s@rs2`
        Warning: `at(dst)` is mandatory -- `copy()` moves the head internally,
        and without repositioning the comparison runs on the wrong cell
        (observed: the comparison result was written to cell 0).
        """
        e = self.e
        e.copy(dst, e.reg(rs1))
        e.at(0, dst)
        e.raw(("s" if signed else "t") + f"1@{e.reg(rs2)}")

    def invert_flag(self, cell: int) -> None:
        """cell = 1 - cell (only for 0/1 values)."""
        self.e.at(0, cell)
        self.e.raw("L1#1")

    # ---------------- SYSTEM ----------------
    def gen_system(self, d: dict) -> None:
        """ecall BFSC services, CSR ops, and the privileged control instructions."""
        e = self.e
        word = d["word"]
        f3 = d["f3"]
        csr = (word >> 20) & 0xFFF
        if f3 in (1, 2, 3, 5, 6, 7):
            self.gen_csr(d, csr)
            return
        if f3 != 0:
            raise LowerError(f"未实现的 SYSTEM 指令 0x{word:08x}")
        if csr == 0:
            # ecall: dispatch on a7
            for svc, body in ((1, self.svc_exit), (2, self.svc_putc),
                              (3, self.svc_getc)):
                e.copy(e.T0, e.reg(17))
                e.at(0, e.T0); e.raw(f"X1#0x{svc:08x}")
                e.is_zero(e.T1, e.T0)
                e.flag_open(e.T1)
                e.zero(e.T1)
                body()
                e.flag_close(e.T1)
        elif csr == 0x001:                         # ebreak
            self.svc_exit()
        elif csr == 0x302:                         # mret
            cell = self.csr_cells.get(0x341)
            if cell is None:
                raise LowerError("mret 缺少 mepc 状态单元")
            self.set_next_dynamic(cell)
        elif csr in (0x105, 0x120):                # wfi, sfence.vma
            pass
        else:
            raise LowerError(f"未实现的 SYSTEM 指令 0x{word:08x}")

    def gen_csr(self, d: dict, csr: int) -> None:
        """CSRRW/CSRRS/CSRRC and immediate forms over the small CSR cell file."""
        e = self.e
        f3 = d["f3"]
        rd, rs1 = d["rd"], d["rs1"]
        read_only = csr in (0xF11, 0xF12, 0xF13, 0xF14)
        cell = self.csr_cells.get(csr)
        if cell is None and not read_only:
            raise LowerError(f"CSR 0x{csr:03x} 没有分配状态单元")
        old, new, tmp = e.T0, e.T1, e.T2
        if read_only:
            e.zero(old)
        else:
            e.copy(old, cell)
        is_imm = f3 >= 5
        write_needed = f3 in (1, 5) or rs1 != 0
        if write_needed:
            if f3 in (1, 5):                       # write
                if is_imm:
                    e.setc(new, rs1)
                else:
                    e.copy(new, e.reg(rs1))
            elif f3 in (2, 6):                     # set bits
                e.copy(new, old)
                if is_imm:
                    if rs1:
                        e.setc(tmp, rs1)
                        e.or_to(new, tmp)
                else:
                    e.or_to(new, e.reg(rs1))
            else:                                  # clear bits
                e.copy(new, old)
                if is_imm:
                    if rs1:
                        e.setc(tmp, rs1)
                        e.not_(tmp)
                        e.and_to(new, tmp)
                else:
                    e.copy(tmp, e.reg(rs1))
                    e.not_(tmp)
                    e.and_to(new, tmp)
            if not read_only:
                e.copy(cell, new)
        if rd != 0:
            self.set_reg(rd, old)

    def svc_exit(self) -> None:
        e = self.e
        e.copy(e.EXIT, e.reg(10))
        e.at(0, e.RUN); e.raw("z1")     # RUN = 0 -> outer loop exits

    def svc_putc(self) -> None:
        e = self.e
        self.e.at(0, self.e.reg(10))
        self.e.raw(".1")

    def svc_getc(self) -> None:
        e = self.e
        e.at(0, e.reg(10))
        e.raw(",1")

    def gen_slt_var(self, d: dict, signed: bool) -> None:
        e = self.e
        rd, rs1, rs2 = d["rd"], d["rs1"], d["rs2"]
        if rd == 0:
            return
        r = e.reg(rd)
        if rs1 == rs2:
            e.zero(r)
            return
        if rs1 == 0:
            if signed:
                e.copy(r, e.reg(rs2))
                e.at(0, r)
                e.raw("J1#0x00000001")
                self.invert_flag(r)
            else:
                e.is_nonzero(r, e.reg(rs2))
            return
        if rs2 == 0:
            if signed:
                if rd != rs1:
                    e.copy(r, e.reg(rs1))
                e.at(0, r)
                e.raw("J1#0")
            else:
                e.zero(r)
            return
        if rd == rs1:
            e.at(0, r)
            e.raw(("s" if signed else "t") + f"1@{e.reg(rs2)}")
            return
        if rd == rs2:
            e.copy(e.T0, e.reg(rs2))
            e.copy(r, e.reg(rs1))
            e.at(0, r)
            e.raw(("s" if signed else "t") + f"1@{e.T0}")
            e.zero(e.T0)
            return
        e.copy(r, e.reg(rs1))
        e.at(0, r)
        e.raw(("s" if signed else "t") + f"1@{e.reg(rs2)}")

    def gen_shift_var(self, d: dict, left: bool, arith: bool) -> None:
        # Save the count before writing rd, which may also be rs2.
        e = self.e
        rd, rs1, rs2 = d["rd"], d["rs1"], d["rs2"]
        if rd == 0:
            return
        r = e.reg(rd)
        if rs2 == 0:
            if rd != rs1:
                e.copy(r, e.reg(rs1))
            return
        if rs1 == 0:
            e.zero(r)
            return
        n = e.T0
        e.copy(n, e.reg(rs2))
        e.at(0, n)
        e.raw("A1#0x0000001f")
        if rd != rs1:
            e.copy(r, e.reg(rs1))
        shift = e.shl if left else e.sar if arith else e.shr
        e.flag_open(n)
        e.at(0, n)
        e.raw("-1")
        shift(r, 1)
        e.flag_close(n)


class LowerError(Exception):
    pass
