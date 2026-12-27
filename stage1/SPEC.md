# stage1 specification (three-tape 32-bit Brainfuck with word operations)

[简体中文](SPEC.zh.md)

This file is the authoritative specification for stage1. Implementations
(`ref_s1.py`, `s1_to_bf.py`) must follow it.

## 1. Base model

- Three tapes `1` `2` `3`, each with its own data pointer `P1 P2 P3`, initially 0.
- Each cell is a 32-bit unsigned integer, wrapping modulo `2^32`.
- All cells start at 0. Pointers must not be negative (`<N` at 0 is an error).
- Instructions are written as operator + tape number, e.g. `+1`, `>3`, `[2`.
- `.N` outputs the low byte of the current cell. `,N` reads one byte into the low
  byte and clears the upper 24 bits (EOF reads 0).

### 1.1 Base instructions

| Instruction | Semantics |
| --- | --- |
| `+N` | `C += 1 (mod 2^32)` |
| `-N` | `C -= 1 (mod 2^32)` |
| `>N` | `P += 1` |
| `<N` | `P -= 1` (error when `P == 0`) |
| `>N#k` / `<N#k` | move right/left by `k` cells (`k` is a 32-bit unsigned literal; result must not be negative) |
| `[N` | if `C == 0`, jump past the matching `]N` |
| `]N` | if `C != 0`, jump back to just after the matching `[N` |
| `{N` / `}N` | like `[N` / `]N` but test only the low byte of `C` |
| `.N` | output `C & 0xFF` |
| `,N` | `C = input byte` (EOF = 0) |

A counted move is still one stage1 instruction. Translation to stage0 only
updates the compile-time head position.

`YN@k:hex` writes consecutive hex bytes as little-endian 32-bit words into tape
`N` starting at cell `k`. The data length must be a multiple of 4 bytes. The
head does not move.

A small example:

```
+1+1+1          tape 1 cell 0 = 3
>1+1+1          move to tape 1 cell 1 and increment it twice
[1  ...  ]1     loop while tape 1 cell 0 is nonzero
Y2@0:78563412   tape 2 cell 0 = 0x12345678 (little-endian)
```

## 2. Operands and three operand forms

Notation: current cell `C = tape_N[P_N]`.

Every operand-taking instruction (binary operations in §3.1, immediate family
in §4, and the `c`/`w` transfers in §3.3) has three mutually exclusive forms:

| Form | Syntax | Operand O |
| --- | --- | --- |
| Adjacent | `qN` | `O = tape_N[P_N + 1]` |
| Immediate | `qN#5` | `O` is the compile-time constant 5 |
| Absolute index | `qN@7` | `O = tape_N[7]` (compile-time constant index) |

Immediate addressing is described in §4. In all forms the tape number anchors
the syntax: after the tape number only `#`, `@` or end of instruction can follow.

The `@` form is the key to static addressing: it lets the compiler place
registers, accumulators and temporaries at fixed addresses known at compile
time. All operations become static-offset accesses, O(1) for the polyfill and
a register machine for the upper layer.

Side effects differ by form:

| Form | Is O cleared after the operation? |
| --- | --- |
| `qN` (adjacent) | Yes |
| `qN@k` (absolute index) | No (the source can be reused) |
| `qN#lit` (immediate) | Not applicable |

For example, with `C = tape[P]` and `O = tape[P+1]`:

```
q1          C = C + O; O becomes 0
q1@7        C = C + tape[7]; tape[7] is unchanged
q1#5        C = C + 5
c1@7        C = tape[7] (absolute-index transfer)
x1          swap C and tape[P+1]
```

The adjacent form is useful when a value is produced right next to the
accumulator (for example by an earlier `cN` or `wN`); the absolute form is used
for named registers and temporaries that must survive repeated reads.

### 2.1 Unary and transfer operands

Unary instructions (`~ g h i n z`) use only `C` and have no operand form.
Transfers (`c w x`) have an adjacent form; `c`/`w` also have an absolute-index
form (§3.3).

## 3. Word operations

### 3.1 Binary operations, `O` handled by §2

| Instruction | Semantics |
| --- | --- |
| `qN` | `C = C + O` |
| `rN` | `C = C - O` |
| `&N` | `C = C & O` |
| `\|N` | `C = C \| O` |
| `^N` | `C = C ^ O` |
| `*N` | `C = (C * O) mod 2^32` |
| `uN` | `C = (C * O) >> 32` (high 32 bits of unsigned product) |
| `dN` | `C = C / O` (unsigned; `O==0` → `0xFFFFFFFF`) |
| `eN` | `C = C % O` (unsigned; `O==0` → `C`) |
| `sN` | `C = ((i32)C < (i32)O) ? 1 : 0` (signed) |
| `tN` | `C = (C < O) ? 1 : 0` (unsigned) |

### 3.2 Unary operations

| Instruction | Semantics |
| --- | --- |
| `~N` | `C = ~C` |
| `gN` | `C = C << 1 (mod 2^32)` |
| `hN` | `C = C >> 1` (logical) |
| `iN` | `C = (i32)C >> 1` (arithmetic) |
| `nN` | `C = (C == 0) ? 1 : 0` |
| `zN` | `C = 0` |

### 3.3 Transfers

All transfers preserve the source unless noted.

| Instruction | Semantics |
| --- | --- |
| `cN` | `C = tape[P+1]` |
| `cN@k` | `C = tape[k]` |
| `wN` | `tape[P+1] = C` |
| `wN@k` | `tape[k] = C` |
| `xN` | swap `C` and `tape[P+1]` |
| `fN@k` | `tape[P+1] = tape[k + (C & 65535)]` (`k >= 256`) |
| `FN@k` | `tape[k + (C & 65535)] = tape[P+1]` (`k >= 256`) |
| `fN%k` | `tape[P+1] = tape[k + (C & 0xFFFFFF)]` (`k >= 65536`) |
| `FN%k` | `tape[k + (C & 0xFFFFFF)] = tape[P+1]` (`k >= 65536`) |

Indirect access preserves the index cell `C` unless the write target is `C`
itself. The target is computed from the index before the write. The `@` form
keeps the 16-bit index range used by ordinary memory banks; the `%` form is
the 24-bit range used for large banks and requires a base cell at least
65536 so the largest rewind stride stays on the tape.

## 4. Immediate operations

Immediate operations do not need an operand cell: at the BF level they lower to
static masks and static carry chains, much cheaper than two-variable
operations. RV32I `addi`/`andi`/`ori`/`xori`/`slli`/`srli`/`srai`/`slti`/`lui`/
`auipc` rely on this group.

Syntax: operator + tape number + `#` + literal, no spaces. Three literal forms:

| Form | Meaning | Example |
| --- | --- | --- |
| `#123` | decimal (default) | `a1#5` → add 5 |
| `#0x1F` / `#0X1f` | hexadecimal | `A1#0xFF00` |
| `#0b1010` | binary | `A1#0b11110000` |

Literals are truncated to 32 bits (`#0x100000000` is `0`). Bare hexadecimal
without a prefix is invalid: `a1#FF` is an error; write `a1#0xFF` or `a1#255`.

Because the tape number comes before `#`, the syntax is unambiguous. For
example, `a1#0x10` adds 16 to tape 1's current cell, `A1#0b11110000` masks it
with `0xF0`, and `G1#4` shifts it left by 4. The tape number is always a single
digit `1`, `2` or `3`; a literal such as `#12` is a decimal value, not tape 12.

| Instruction | Semantics |
| --- | --- |
| `kN#H` | `C = H` |
| `aN#H` | `C = C + H` |
| `bN#H` | `C = C - H` |
| `AN#H` | `C = C & H` |
| `ON#H` | `C = C \| H` |
| `XN#H` | `C = C ^ H` |
| `MN#H` | `C = C * H` |
| `DN#H` | `C = C / H` (unsigned; `H==0` → `0xFFFFFFFF`) |
| `EN#H` | `C = C % H` (unsigned; `H==0` → `C`) |
| `GN#H` | `C = C << H` (`H = 0..31`; `H>=32` → 0) |
| `HN#H` | `C = C >> H` (logical; `H>=32` → 0) |
| `IN#H` | `C = (i32)C >> H` (arithmetic; `H>=32` → sign fill) |
| `LN#H` | `C = (C < H) ? 1 : 0` (unsigned) |
| `JN#H` | `C = ((i32)C < (i32)H) ? 1 : 0` (signed) |

### 4.1 Equivalences

Binary operations in §3.1 can also take an immediate operand; they are
equivalent to the immediate mnemonics:

```
q1#5   ≡   a1#5
r1#5   ≡   b1#5
&1#5   ≡   A1#5
...
```

Both spellings are legal and denote the same operation. The stage2 generator
(`stage2/rv32i_to_s1.py`) uses the `q/r/&/|/^/...` + `#` spelling so that binary
operations have one set of mnemonics and three operand forms.

`k / a / b / A / O / X / M / D / E / G / H / I / L / J` are readability aliases;
an implementation may map them to a single `(op, form)` table.

## 5. Byte-lane operations

A 32-bit cell is viewed as 4 bytes: `byte_j = (C >> (8*j)) & 0xFF`, `j = 0..3`.

Syntax: `p`/`P` + tape number + `=` + byte index (`0`–`3`).

| Instruction | Semantics |
| --- | --- |
| `pN=j` | extract: `O = (C >> (8*j)) & 0xFF`; `C` unchanged |
| `PN=j` | insert: `C = (C & ~(0xFF << (8*j))) \| ((O & 0xFF) << (8*j))`; `O` unchanged |

Neither destroys the other operand, so they can be used repeatedly. Use `xN` to
move an extracted byte into `C`.

## 6. Comments and whitespace

- `#` to end of line is a comment, except as the prefix of an immediate literal
  or a counted move (`>N#k` / `<N#k` with a digit after `#`).
- Whitespace (space, tab, newline, carriage return) is ignored.
- Any other undefined character is an error. The polyfill must be strict and not
  silently treat unknown characters as comments.

## 7. Relation to stage0

stage0 is standard Brainfuck (8-bit cells, unbounded tape to the right).
`s1_to_bf.py` translates a stage1 program into an equivalent stage0 program.

Performance requirement: the stage0 code emitted for each stage1 instruction
must execute in O(1) steps, independent of tape position and runtime values.
See [../LOWERING.md](../LOWERING.md).

## 8. Operand position and scope

`O` is at `C+1` for the adjacent form, therefore:

- `.N` / `,N` / `[N` / `]N` / `{N` / `}N` look only at `C`;
- binary operations clear `C+1` (adjacent form); the generator must ensure no
  live data is at `P+1`, or save it first with `cN` / `wN`;
- two-operand instructions do not change the pointer.
