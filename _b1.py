import sys, json
sys.path.insert(0,"tools"); sys.path.insert(0,"stage1"); sys.path.insert(0,"stage3")
from rv32i_to_s1 import RV32Compiler, decode
import ref_s1
img=open("build/arr.bin","rb").read()
m=json.loads(open("build/arr.json",encoding="utf-8").read())
c=RV32Compiler(img, m["symbols"], m["symbols"]["main_"]["addr"])
c.build_blocks(); c.scan_sp_consts()
# 块1 完整执行，对比模拟器
st,addrs=c.blocks[1]
print("块1 指令:")
for a in addrs:
    d=decode(c.words[a])
    print(f"  0x{a:x} {d['kind']:6s} rd=x{d['rd']} rs1=x{d['rs1']} rs2=x{d['rs2']} imm={d.get('imm')}")
