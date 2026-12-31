"""Compare RV32I block-local code generation with the RV32 simulator.

Run python tests/test_codegen_rv32.py from the repository root. Each test
assembles an image, executes its generated stage1 program and compares the
entire register file and output with an independent RV32 execution. Loads
from data keep selected operands unknown to the optimizer. Instruction
owners let the tests distinguish an optimized operation from unrelated
code in the dispatcher.
"""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / name) for name in ("stage1", "stage2")]

from ref_s1 import run
from rv32i_sim import RV32Sim
from rv32i_to_s1 import RV32Compiler
from rvasm import assemble


class CodegenRV32Test(unittest.TestCase):
    def compare(self, body, data="0x80000021", inp=b""):
        asm = assemble(f"""
.text
main:
    {body}
    ret
.data
.balign 4
seed: .word {data}
""")
        compiler = RV32Compiler(asm.image, asm.symbols, asm.entry_addr,
                                base=asm.base, sections=asm.symbol_json["sections"],
                                ram_bytes=128)
        source = compiler.gen()
        sim = RV32Sim(asm.image, base=asm.base).run(
            asm.entry_addr, sp=compiler.sp_init, inp=inp, max_steps=10_000)
        result = run(source, input_bytes=inp, limit=1_000_000)
        self.assertEqual(result.tapes[0][:32], sim.x)
        self.assertEqual(result.out, sim.out)
        lines = source.splitlines()
        self.assertEqual(len(lines), len(compiler.line_owners))
        # Exclude ret (the last code word), which uses a runtime mask.
        end = f"insn:0x{max(compiler.words):08x}"
        return [line for owner, line in zip(compiler.line_owners, lines)
                if owner.startswith("insn:") and owner != end]

    def test_fold_rv32i_constants(self):
        ops = self.compare("""
    li t0, 0x80000001
    li t1, -1
    li t2, 63
    add a0, t0, t0
    sub a1, a0, t0
    sll a2, t0, t2
    srl a3, t0, t2
    sra a4, t0, t2
    xor a5, t0, t1
    and a6, t0, a5
    or a7, a5, t0
    slt s0, t0, t1
    sltu s1, t1, t0
    sltiu s2, t0, -1
    slti s3, t0, -1
    srai s4, t0, 31
    addi s5, t0, 1024
    auipc s6, 1
    addi s6, s6, -1
    add zero, t0, t1
""")
        self.assertTrue(ops)
        self.assertTrue(all(op.startswith((">", "<", "k1#")) for op in ops), ops)

    def test_full_width_immediates_and_aliases(self):
        ops = self.compare("""
    la t0, seed
    li a0, 42
    lw a0, 0(t0)
    li t1, 0x80000001
    li t2, 63
    sra a1, a0, t2
    sll a2, a0, t2
    srl t2, a0, t2
    add a3, t1, a0
    slt a4, a0, t1
    sltu a5, a0, t1
    xor a6, t1, a0
    or a7, a0, t1
    and a0, t1, a0
    sub t1, a0, t1
""")
        for op in ("I1#0x0000001f", "H1#0x0000001f", "G1#0x0000001f",
                   "A1#0x80000001", "a1#0x7fffffff"):
            self.assertIn(op, ops)

    def test_service_and_block_invalidation(self):
        self.compare("""
    li a0, 7
    li a7, 3
    ecall
    addi a1, a0, 1
    li t1, 3
again:
    add a0, a0, t1
    addi t1, t1, -1
    bnez t1, again
    li a7, 2
    ecall
""", inp=b"A")

    def test_input_invalidates_constant_address(self):
        # The input byte changes which instruction word a1 reads.
        self.compare("""
    li a0, 0
    li a7, 3
    ecall
    lw a1, 0(a0)
""", inp=b"\x04")

    def test_computed_address_survives_store_immediate(self):
        # The low five bits of the store offset encode the number of t0.
        # Reusing this address must not need either shared memory service.
        ops = self.compare("""
    la t0, seed
    li t1, 1
    slli t1, t1, 2
    add t0, t0, t1
    li t2, 123
    sb t2, 5(t0)
    lw a0, 4(t0)
""", data="1, 2, 3")
        writes = [op[3:] for op in ops if op.startswith("w1@")]
        self.assertEqual(len(writes), 1)
        self.assertEqual(ops[-1], f"c1@{writes[0]}")

    def test_jalr_with_bypassed_auipc(self):
        self.compare("""
    la t0, right
    j indirect
wrong:
    auipc t0, 0
indirect:
    jr t0
right:
    li a0, 77
""")

    def test_jalr_with_constant_target_and_alias(self):
        ops = self.compare("""
    la t0, right
    addi t0, t0, 1
    jalr t0, 0(t0)
    li a0, 1
right:
    addi a1, t0, 2
""")
        self.assertNotIn("A1#0xfffffffe", ops)

    def test_jalr_creates_unlabeled_entry(self):
        # The instruction at byte 12 is inside a fall-through block until
        # analysis discovers the target. The low bit is ignored by JALR.
        self.compare("""
    li t0, 13
    jalr t0, 0(t0)
    li a1, 99
    li a0, 42
""")

    def test_jalr_target_derived_from_unknown_operand(self):
        # The target at byte 16 is inside the fall-through block. Its
        # guard must be discovered even though t1 is unknown on entry.
        for op in ("sub t1, t1, t1", "xor t1, t1, t1", "slt t1, t1, t1",
                   "sltu t1, t1, t1", "sltu t1, t1, zero", "sltiu t1, t1, 0",
                   "andi t1, t1, 0", "and t1, zero, t1", "and t1, t1, zero",
                   "sll t1, zero, t1", "srl t1, zero, t1", "sra t1, zero, t1"):
            with self.subTest(op=op):
                self.compare(f"""
    {op}
    addi t1, t1, 16
    jalr t0, 0(t1)
    li a1, 99
    li a0, 42
""")

    def test_jalr_from_extreme_values(self):
        # The first three expressions produce -1. The comparisons produce
        # zero. Both lead to the same unlabeled instruction at byte 20.
        for setup, op, offset in (
                ("nop", "ori t1, t1, -1", 21),
                ("li t2, -1", "or t1, t2, t1", 21),
                ("li t2, -1", "sra t1, t2, t1", 21),
                ("li t2, -1", "sltu t1, t2, t1", 20),
                ("lui t2, 0x80000", "slt t1, t1, t2", 20)):
            with self.subTest(op=op):
                self.compare(f"""
    {setup}
    {op}
    addi t1, t1, {offset}
    jr t1
    li a1, 99
    li a0, 42
""")

    def test_newly_reachable_load_keeps_next_jalr_base(self):
        # Only the first jump reveals the block starting at 12. Its load
        # is static, so the second jump can use the preceding t1 value.
        self.compare("""
    li t0, 12
    jr t0
    li a0, 99
    li t1, 32
    lw a1, 0(zero)
    jr t1
    li a0, 100
    li a0, 101
    li a0, 42
""")

    def test_m_extension_stays_dynamic(self):
        self.compare("""
    li t0, 0x80000001
    li t1, 3
    mul t0, t0, t1
    addi a0, t0, 1
    divu t1, a0, t1
    xor a1, t1, a0
""")

    def test_derived_zero_and_complemented_branch(self):
        ops = self.compare("""
    la t0, seed
    lw t1, 0(t0)
    sub a0, t1, t1
    sltu a1, t1, a0
    xor a2, t1, t1
    addi a3, a1, -1
    bne a3, t1, done
    li a4, 1
done:
""")
        # Test t1 == -1 once. BNE swaps the successors of this predicate.
        self.assertIn("X1#0xffffffff", ops)
        self.assertEqual([op for op in ops if op.startswith("L1#")],
                         ["L1#0x00000001"])

    def test_branch_polarity_and_extrema(self):
        # Exercise both orders, two unknown operands and a constant pair.
        for op in ("beq", "bne", "blt", "bge", "bltu", "bgeu"):
            for constant in (0, 0x7fffffff, 0x80000000, 0xffffffff):
                for lhs, rhs in (("t1", "t2"), ("t2", "t1"), ("t1", "t3"),
                                 ("t2", "zero")):
                    with self.subTest(op=op, value=constant, lhs=lhs, rhs=rhs):
                        self.compare(f"""
    la t0, seed
    lw t1, 0(t0)
    lw t3, 4(t0)
    li t2, 0x{constant:08x}
    {op} {lhs}, {rhs}, done
    addi a0, a0, 1
done:
""", data="0x80000000, 0x7fffffff")


if __name__ == "__main__":
    unittest.main()
