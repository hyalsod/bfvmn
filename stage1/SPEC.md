# stage1 specification (three-tape 32-bit Brainfuck with word operations)

[简体中文](SPEC.zh.md)

This specification defines the stage1 instructions and their effects on
the three tapes. The [reference interpreter](ref_s1.py) executes stage1
directly. The [translator](s1_to_bf.py) lowers the subset described in
[LOWERING.md](../LOWERING.md) to standard Brainfuck.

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

`YN@k:hex` writes one or more little-endian 32-bit words to tape `N`,
starting at decimal cell index `k`. Each word takes eight consecutive hex
digits in byte order. Only the specified cells are overwritten. Gaps
between runs keep their contents, and all stage1 pointers stay put.
The following example outputs the byte `0x78` twice.

```
k1#2                       # tape 1, cell 0 is the loop counter
Y2@0:78563412 Y2@8:01000000
[1 .2 -1 ]1                # tape 2, cell 0 holds 0x12345678
```

## 2. Operands and three operand forms

Let `C = tape_N[P_N]` denote the current cell. The binary operations in
§3.1 accept one of three forms for the second operand `O`.

| Form | Syntax | Operand O |
| --- | --- | --- |
| Adjacent | `qN` | `O = tape_N[P_N + 1]` |
| Immediate | `qN#5` | `O` is the compile-time constant 5 |
| Absolute index | `qN@7` | `O = tape_N[7]` (compile-time constant index) |

For these operations `@k` names a fixed cell, so the compiler can place
registers and temporaries at known addresses. The indirect transfers in
§3.3 use `@k` or `%k` as a base for a runtime index. Immediate literal
syntax is defined in §4.

The operand form determines whether a binary operation consumes its source.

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

For `f` and `F`, `k` is a decimal base cell number. The minimum base is 256
for `@` and 65536 for `%`. The index width limits only the offset added to
the base. The addition preserves any carry out of the index bits. For
example, `k1#0x10001 f1@256` reads cell 257, while `k1#0x10001 f1%65536`
reads cell 131073.

Both instructions compute the target from the original `C` and leave the
pointer in place. A store that targets `C` replaces it with `tape[P+1]`.
If the target equals `P+1`, both load and store leave that word unchanged.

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

Decimal literals must fit in 32 bits. Hexadecimal and binary immediates
keep their low 32 bits (`#0x100000000` is `0`). Counted moves require a
32-bit count in every base. A hexadecimal literal needs its prefix, so
write `a1#0xFF` or `a1#255` for an addition of 255.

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

The immediate forms of `q r & | ^ * d e s t` correspond to
`a b A O X M D E J L` respectively. The unsigned high product uses
`uN#H`. The constant assignment and shifts `k G H I` take only immediates.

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

stage0 is standard Brainfuck with 8-bit cells and a tape extending to the
right. The translator tracks all three stage1 pointers at compile time.
Programs intended for translation must restore all three pointer positions
at the end of each loop body so the next iteration uses the same addresses.

A single stage1 instruction can require many BF steps. Direct transfers
depend on the distance between operands, indexed transfers also depend on
the runtime index, and `Y` depends on the gap and the number of words.
See [LOWERING.md](../LOWERING.md) for the layout and cost model.

## 8. Operand position and scope

`O` is at `C+1` for the adjacent form, therefore:

- `.N` / `,N` / `[N` / `]N` / `{N` / `}N` look only at `C`;
- binary operations clear `C+1` (adjacent form); the generator must ensure no
  live data is at `P+1`, or save it first with `cN` / `wN`;
- two-operand instructions do not change the pointer.
