import os
import sys; sys.path.insert(0, "tools")
from bfcore import BF
from bfasm_bytes import ByteMixin
import bfref

class BF2(ByteMixin, BF): pass

ok = fail = 0
def chk(name, cond, extra=""):
    global ok, fail
    if cond: ok += 1
    else: fail += 1; print(f"  FAIL {name} {extra}")

def run(b, n=1024):
    t, steps, out = bfref.run_tape(b.code(), tape_size=n)
    return t, steps

print("=== if_bit / if_bit_else ===")
# 注意：body 回调是在**代码生成期**执行的，不是运行期。所以要验证 if_bit 的
# 语义，必须看**运行时磁带效果**（body 里写一个可观测的 cell）。
for f in (0, 1):
    b = BF2()
    b.setv(10, f)
    b.if_bit(10, lambda: b.setv(30, 99), 20, 21)
    t, _ = run(b)
    chk(f"if_bit({f}) body runs iff f==1", t[30] == (99 if f else 0), t[30])
    chk(f"if_bit({f}) keeps f", t[10] == f, t[10])

    b = BF2(); b.setv(10, f)
    b.if_bit_else(10, lambda: b.setv(30, 7), lambda: b.setv(30, 9), 20, 21)
    t,_ = run(b)
    chk(f"if_bit_else({f})", t[30]==(7 if f else 9), t[30])
    chk(f"if_bit_else keeps f({f})", t[10]==f, t[10])

print("=== bits_to_byte ===")
for val in (0, 1, 5, 0x41, 0x80, 0xFF, 0x7F, 0xAA):
    b = BF2()
    for i in range(8):
        b.setv(100+i, (val>>i)&1)
    b.bits_to_byte([100+i for i in range(8)], 50, 200, 201)
    t,_ = run(b, 4096)
    chk(f"bits_to_byte({val:#x})", t[50]==val, t[50])
    # input bits preserved
    good = all(t[100+i]==((val>>i)&1) for i in range(8))
    chk(f"bits_to_byte keeps bits({val:#x})", good)

print("=== byte_to_bits ===")
for val in (0, 1, 2, 5, 0x41, 0x80, 0xFF, 0x7F, 0xAA, 0x55):
    b = BF2()
    b.setv(50, val)
    W = [100+i for i in range(8)]
    b.byte_to_bits(50, W, 10, 11, 12, 13, 14, 15)
    t,steps = run(b, 4096)
    got = sum(t[W[i]]<<i for i in range(8))
    chk(f"byte_to_bits({val:#x})", got==val, f"got {got:#x}")
    chk(f"byte_to_bits keeps src({val:#x})", t[50]==val, t[50])
    if val == 0xAA: print(f"  steps for 0xAA: {steps}")

print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
