# stage1 — three-tape 32-bit Brainfuck

[简体中文](README.zh.md)

stage1 sits between RV32I and standard Brainfuck. It is still a Brainfuck-like
language (three tapes, one pointer per tape, loop instructions), but it adds
32-bit cells, word operations, absolute-index operands and immediate operands.
That combination gives the upper compiler a register machine while keeping the
polyfill to standard Brainfuck small and regular.

[SPEC.md](SPEC.md) defines the language and its instruction semantics.

## Files

| File | Purpose |
| --- | --- |
| [SPEC.md](SPEC.md) | language specification (authoritative) |
| [ref_s1.py](ref_s1.py) | Python reference interpreter |
| [s1_to_bf.py](s1_to_bf.py) | stage1 → stage0 (standard Brainfuck) |
| [bfcore.py](bfcore.py) | BF code buffer and absolute head tracking, base class for macro libraries |
| [bytebf.py](bytebf.py) | 4×8-bit byte-lane macro library |
| [wordops.py](wordops.py) | 32-bit runtime word operations (both operands are runtime values) |
| [runtimeops.py](runtimeops.py) | runtime bitwise, shift and comparison operations |

## Language summary

Three independent tapes `1` `2` `3`, each with its own data pointer initially at
0. Cells are 32-bit unsigned integers wrapping modulo `2^32`. Pointers must not
be negative (`<N` at 0 is a runtime error).

Instructions are operator + tape number with no space: `+1`, `[2`, `>3`, `.1`.
For example, `+1+1+1` adds 3 to tape 1's current cell, `>1#4` moves tape 1's
pointer four cells right in one instruction, and `z2` clears tape 2's current
cell.

| Category | Instructions |
| --- | --- |
| Base | `+N` `-N` `>N` `<N` `[N` `]N` `{N` `}N` `.N` `,N` |
| Word binary | `q r & \| ^ * u d e s t` |
| Word unary | `~ g h i n z` |
| Transfer | `c w x` |
| Immediate | `kN#v` `aN#v` … `JN#v` (decimal / `0x` / `0b`) |
| Absolute index | `qN@k` `cN@k` `wN@k` … (compile-time constant index) |
| Indirect word access | `fN@k` / `FN@k` (16-bit index), `fN%k` / `FN%k` (24-bit index) |
| Byte lane | `pN=j` (extract byte j) / `PN=j` (insert byte j) |
| Data | `YN@k:hex` |

### Three operand forms for binary operations

| Form | Syntax | Operand | After operation |
| --- | --- | --- | --- |
| Adjacent | `qN` | `tape[P+1]` | cleared |
| Immediate | `qN#5` | constant 5 | not applicable |
| Absolute index | `qN@7` | `tape[7]` | preserved |

Absolute operands let the compiler place registers and temporaries at fixed
addresses. In an indirect access the current word supplies an index, and the
next word holds the data. For example, `k1#3 f1%65536` reads cell 65539 into
the next cell without moving the stage1 pointer. See [SPEC.md](SPEC.md) for
the base limits and masking rules.

## Polyfill constraints

The translator reports an error for unsupported instructions. See
[LOWERING.md](../LOWERING.md) and [LIMITATIONS.md](../LIMITATIONS.md)
for coverage.

The translator tracks stage1 pointers at compile time. Pointer instructions
emit no BF. Each loop body must restore all three pointers. A direct
operation moves the BF head to known bytes, while an indirect access uses
loops to reach the indexed word and return. Each word occupies four byte
lanes. See [LOWERING.md](../LOWERING.md) and
[REPRESENTATION.md](../REPRESENTATION.md) for the layout and cost model.

[Translation tests](../tests/test_translation.py) compare the generated BF
with the [reference interpreter](ref_s1.py) on the same stage1 programs.
Additional tests cover [combined copies and comparisons](../tests/test_codegen_s1.py)
and [indexed access and sparse initialization](../tests/test_indexed_walk.py).
