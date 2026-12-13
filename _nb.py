import sys, json
sys.path.insert(0,"tools"); sys.path.insert(0,"stage3")
from rv32i_to_s1 import RV32Compiler, decode
img=open("build/arr.bin","rb").read()
m=json.loads(open("build/arr.json",encoding="utf-8").read())
c=RV32Compiler(img, m["symbols"], m["symbols"]["main_"]["addr"])
c.build_blocks()
print("块数:", len(c.blocks), " entry block:", c.block_of(c.entry))
# NEXT 怎么会是 16？
# setc(NEXT, i) 里 i 是块号 0..8，不可能 16
print()
print("检查块0 的指令（会 set NEXT=16?）")
for a in c.blocks[0][1]:
    d=decode(c.words[a])
    print(f"  0x{a:x} {d['kind']:6s} rd=x{d['rd']} rs1=x{d['rs1']} imm={d.get('imm')}")
