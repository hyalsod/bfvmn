# stage2/rvasm.py — RV32I assembler and linker

[简体中文](README_rvasm.zh.md)

Pure Python 3 standard library implementation with no third-party packages.

It assembles GNU as syntax `.s` files produced by GCC into a flat binary image
and a symbol table JSON for the downstream stage1 compiler.

```
C source
  │  riscv-none-elf-gcc -march=rv32i -mabi=ilp32 -O2 -nostdlib -ffreestanding -mno-relax -S
  ▼
RV32I assembly (.s, GNU as syntax)
  │  stage2/rvasm.py
  ▼
flat binary image (.bin) + symbol table (.json)
  │  stage2/rv32i_to_s1.py
  ▼
stage1 program → BF
```

## 1. Quick start

Compile C to assembly with `-mno-relax`:

```powershell
riscv-none-elf-gcc -march=rv32i -mabi=ilp32 -O2 -nostdlib -ffreestanding -mno-relax -S foo.c -o foo.s
```

Linker relaxation is not supported. With `-mno-relax`, GCC emits
`.option norelax` and does not shrink `call` to a single `jal`. Without it, GCC
may emit relocation sequences that this tool rejects with an explicit error.

Assemble and link:

```powershell
python stage2/rvasm.py foo.s -o foo.bin --sym foo.json --base 0x0 --entry main
```

On success it prints a summary to stdout unless `-q` is given: base address,
section layout, entry address, symbol count, image size, total address-space
size (including `.bss`) and symbol table path.

## 2. Command line

```
python stage2/rvasm.py <input.s> -o <out.bin> [options]

positional
  input.s               input assembly file (GCC output)

required
  -o, --output PATH     output flat binary image

optional
  --sym PATH            output symbol table JSON
  --base ADDR           image base address, default 0x0 (supports 0x prefix and decimal)
  --entry NAME          entry symbol name, default main
  -q, --quiet           do not print the summary
```

Exit codes: `0` success; `1` assembly error (prints an error with line number);
`2` I/O or argument error. Unknown instructions, directives, symbols and
out-of-range immediates are hard errors.

## 3. Output format

### 3.1 Flat binary

Sections are laid out in a fixed order matching real `ld` with an equivalent
linker script:

| Order | Sections | Written to file |
| --- | --- | --- |
| 1 | `.text`, `.text.*`, `.init`, `.fini` | yes |
| 2 | `.rodata`, `.rodata.*`, `.srodata` | yes |
| 3 | `.data`, `.data.*`, `.sdata` | yes |
| 4 | `.bss`, `.bss.*`, `.sbss` | no (occupies address space only) |

Within a category, ordering follows real `ld` wildcard order (for example
`.bss` before `.sbss`, `.data` before `.sdata`), which affects symbol addresses
and `%lo(sym)` immediates.

- Image length is truncated at the end of the last section with contents; `.bss`
  produces no file bytes.
- Sections are not forcibly aligned; `.align` / `.balign` / `.p2align` and the
  4-byte alignment requirement of code sections are respected.
- Executable-section alignment padding follows `gas`: 1-byte nop (`00`), 2-byte
  `c.nop` (`01 00`), 4-byte `addi x0,x0,0` (`13 00 00 00`). Data sections pad
  with `0x00`.
- Executable section sizes are rounded up to the section alignment.

### 3.2 Symbol table JSON

```json
{
  "symbols": {
    "main": {"addr": 308, "size": 176, "type": "func", "section": ".text.startup",
             "global": true},
    "g_counter": {"addr": 484, "size": 4, "type": "object", "section": ".bss",
                  "global": true},
    ".LC0": {"addr": 400, "size": 14, "type": "notype", "section": ".rodata.str1.4",
             "local": true}
  },
  "sections": {
    ".text": {"addr": 0, "size": 308, "flags": "ax", "nobits": false},
    ".bss":  {"addr": 484, "size": 320, "flags": "aw", "nobits": true}
  },
  "entry": "main",
  "image_size": 484,
  "base": 0,
  "mem_size": 808,
  "instructions": [
    {"addr": 0, "size": 4, "line": 12, "text": "addi\tsp,sp,-32", "section": ".text"},
    {"addr": 4, "size": 8, "line": 13, "text": "call\tfoo", "section": ".text"}
  ]
}
```

| Field | Meaning |
| --- | --- |
| `symbols[name].addr` | absolute symbol address (includes `--base`) |
| `symbols[name].size` | byte size from `.size`; 0 if unknown |
| `symbols[name].type` | `func` / `object` / `notype` (from `.type`) |
| `symbols[name].section` | section name |
| `symbols[name].global` | present for global symbols (from `.globl`) |
| `symbols[name].local` | present for compiler-local labels (`.L*`, `.LANCHOR*`, `CSWTCH*`) |
| `sections[name]` | `addr`, `size`, `flags` (subset of `awx`), `nobits` |
| `entry` | entry symbol name (not address) |
| `image_size` | binary file size in bytes (excluding `.bss`) |
| `base` | image base address |
| `mem_size` | total address space needed (including `.bss`) |
| `instructions` | executable-section instruction list: `addr`, `size` (8 for some pseudo-instructions), `line` (`.s` line number), `text`, `section`; used by code heatmaps to map BF ranges back to assembly lines |

Symbols are sorted by `(addr, name)` for binary search.

A small input and its layout illustrate the fields:

```
    .text
    .globl main
main:
    addi sp, sp, -16
    li   a0, 0x12345678
    call foo
    ret
    .data
g:  .word 42
```

After `rvasm.py` with `--base 0 --entry main`, `.text` starts at 0, `main` is at
0, `li` is 8 bytes, `call foo` is 8 bytes, and `.data` follows the aligned end
of `.text`; `g` has type `object` and section `.data`. The `instructions` list
contains one entry per executable instruction with the `.s` line number, so
the heatmap tools can map a BF range back to the exact source line that
generated it.

## 4. Supported syntax

### 4.1 Directives

| Category | Supported |
| --- | --- |
| Sections | `.text` `.data` `.bss` `.rodata` `.section` `.pushsection` `.popsection` `.previous` |
| Symbols | `.globl` `.global` `.local` `.weak` `.extern` `.set` `.equ` `.equiv` `.comm` `.lcomm` |
| Metadata | `.type` `.size` `.file` `.ident` `.option` `.attribute` `.loc` |
| Alignment | `.align` `.balign` `.p2align` (on RISC-V, `.align N` means align to `2^N` bytes) |
| Data | `.byte` `.half` `.short` `.word` `.long` `.int` `.2byte` `.4byte` `.8byte` `.quad` `.dword` `.float` `.double` |
| Blocks | `.zero` `.space` `.skip` `.fill` |
| Strings | `.string` `.asciz` `.ascii` (supports `\n`, `\t`, `\0`, `\xHH`, `\NNN` etc.) |
| Ignored | all `.cfi_*` debug directives, `.section .note.GNU-stack` and similar |

### 4.2 Expressions

C-style integer expressions: `+ - * / % << >> & | ^ ~`, parentheses, unary
minus, `.` (current address), character constants `'a'`, and numeric local
labels `1f` / `1b`.

### 4.3 Base instructions

```
lui auipc jal jalr
beq bne blt bge bltu bgeu
lb lh lw lbu lhu  sb sh sw
addi slti sltiu xori ori andi  slli srli srai
add sub sll slt sltu xor srl sra or and
mul mulh mulhsu mulhu div divu rem remu
fence ecall ebreak
```

### 4.4 Pseudo-instructions

| Pseudo | Expansion |
| --- | --- |
| `nop` | `addi x0, x0, 0` |
| `li rd, imm` | small immediate → `addi`; otherwise `lui` [+ `addi`], 4 or 8 bytes |
| `mv rd, rs` | `addi rd, rs, 0` |
| `not rd, rs` | `xori rd, rs, -1` |
| `neg rd, rs` | `sub rd, x0, rs` |
| `seqz rd, rs` | `sltiu rd, rs, 1` |
| `snez rd, rs` | `sltu rd, x0, rs` |
| `sltz rd, rs` | `slt rd, rs, x0` |
| `sgtz rd, rs` | `slt rd, x0, rs` |
| `sgt rd, rs, rt` | `slt rd, rt, rs` |
| `sgtu rd, rs, rt` | `sltu rd, rt, rs` |
| `beqz` `bnez` `blez` `bgez` `bltz` `bgtz` | base branch with `x0` |
| `bgt` `ble` `bgtu` `bleu` | base branch with swapped operands |
| `j label` | `jal x0, label` |
| `jr rs` | `jalr x0, rs, 0` |
| `ret` | `jalr x0, ra, 0` |
| `jal label` | `jal ra, label` |
| `call sym` | `auipc ra, %pcrel_hi(sym)` + `jalr ra, ra, %pcrel_lo(sym)` |
| `tail sym` | `auipc t1, ...` + `jalr x0, t1, ...` (clobbers `t1`) |
| `la rd, sym` / `lla rd, sym` | `auipc rd, ...` + `addi rd, rd, ...` |
| `lw/lb/lbu/lh/lhu rd, sym` | `auipc rd, ...` + `l* rd, %pcrel_lo(sym)(rd)` |
| `sw/sb/sh rs, sym` | `auipc t1, ...` + `s* rs, ...(t1)` (clobbers `t1`) |

Conditional branches such as `beqz` expand to "inverted branch + `jal`" (4 → 8
bytes) when the target is outside ±4 KiB. `jal` targets outside ±1 MiB are an
error.

### 4.5 Relocation modifiers

GCC 15 emits explicit relocations even with `-mno-relax`:

- `%hi(sym)` / `%lo(sym)` — with `lui` + `addi`/`lw`/`sw`
- `%pcrel_hi(sym)` / `%pcrel_lo(label)` — PC-relative addressing

Both are fully supported and match the real toolchain byte for byte. Unknown
modifiers are an error.

## 5. Unsupported content

| Content | Reason |
| --- | --- |
| A / F / D / C / Zbb extensions | outside RV32I + M |
| CSR instructions (`csrr`/`csrw`/...) | no CSR state model in the image |
| `fence.i` | belongs to Zifencei |
| Linker relaxation | requires cross-section shrinking; compile with `-mno-relax` |
| Unknown instruction / directive | error with line number |
| Undefined symbol | error; libgcc helper names get an extra hint |

## 6. Module API

```python
import sys; sys.path.insert(0, "stage2")
import rvasm

# whole-file assembly
res = rvasm.assemble(open("foo.s", encoding="utf-8").read(),
                     "foo.s", base=0x0, entry="main")
res.image          # bytes: flat image
res.symbol_json    # dict: same content as the JSON file
res.symbols["main"]["addr"]
res.sections       # [{"name": ".text", "addr": 0, "size": ..., "nobits": False, ...}]
res.entry_addr
res.mem_size       # address space needed including .bss
res.warnings       # list[str]

# incremental single-statement assembly (simulator / debugger / JIT)
code, relocs = rvasm.assemble_one("li a0, 0x12345678", pc=0x1000,
                                  symbols={"foo": 0x200}, labels={"bar": 0x300})
# code   -> b'...'          unresolved symbols encoded as 0
# relocs -> [{"offset": 0, "size": 4, "kind": "pcrel_hi",
#             "symbol": "foo", "addend": 0}]
```

Exported tables:

| Name | Purpose |
| --- | --- |
| `ENCODINGS` | `{mnemonic: {"fmt", "opcode", "funct3", "funct7"}}` for all base instructions |
| `PSEUDO_ENCODINGS` | `{pseudo: {"expand": [...], "size": ...}}` expansion descriptions |
| `DECODE_TABLE` | `{(opcode, funct3, funct7): mnemonic}` for disassembly/simulators |
| `REGISTERS` | `{register name: number}`, ABI and `xN` names |

`assemble_one` conventions:

- unknown symbols are encoded as 0 and reported in `relocs` for later fixup;
- unknown instructions still raise `AsmError`;
- `1f` / `1b` numeric local labels are only valid within one statement.

## 7. Implementation notes

```
parse (Parser)          .s text → sections → item list
   ↓
layout (iterative)      recompute symbol addresses and item lengths to a fixed point
   ↓                    (li and out-of-range branches change between 4 and 8 bytes)
emit                    all symbols known → encode items → concatenate sections → flat image
   ↓
symbol table (build_symbol_table)
```

- Three phases, not two: variable-length pseudo-instructions require iterating
  layout to convergence (`MAX_LAYOUT_PASSES = 24`; normal input converges in 2).
  In each pass the parser has already produced the item list; layout recomputes
  addresses and item sizes (for example `li` switching between 4 and 8 bytes, or
  a branch expanding to an inverted branch plus `jal`), then the next pass uses
  the new addresses until nothing changes.
- No relocation table: assembly is linking; all symbols are resolved before emit.
  A symbol used before its definition gets its final address from the last
  layout pass, and `%hi` / `%lo` / `%pcrel_*` are applied during encoding.
- `%pcrel_lo` pairing: scan all `auipc rd, %pcrel_hi(sym)` first to build an
  "auipc address → symbol" map, then resolve `%pcrel_lo(label)` by label address.
  This mirrors the RISC-V ABI convention where the low relocation refers to the
  matching `auipc` instruction's label.
- `li` boundaries: `-2048..2047` uses one `addi`; larger values use `lui`+`addi`,
  or only `lui` when `lo12 == 0` (length is 4 or 8 bytes).
- `lui` / `auipc` immediate semantics match `gas`: the immediate is the 20-bit
  field value directly, range `0..0xFFFFF`, not shifted
  (`lui a0, 0x12345` → `0x12345000`).
- Source is read as UTF-8 with `replace` for invalid bytes; console output only
  relaxes encoding errors so Chinese Windows GBK consoles work.

## 8. Tests

```powershell
python tests/test_rvasm.py
```

`test_rvasm.py` compiles C snippets with real GCC, assembles with `rvasm`, also
assembles and links with real `gas` + `ld` using a linker script matching the
section order above, compares the two images byte for byte, and compares
`objdump` disassembly mnemonic by mnemonic. It also covers handwritten `.s`
cases, alignment and section ordering, error paths and the CLI. Toolchain lookup
order: `RVASM_TOOLCHAIN` → `build/tc/x/xpack-riscv-none-elf-gcc-15.2.0-1/bin`
→ `riscv-none-elf-gcc` on `PATH`.
