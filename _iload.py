import sys, json
sys.path.insert(0,"tools"); sys.path.insert(0,"stage1"); sys.path.insert(0,"stage3")
from rv32i_to_s1 import RV32Compiler
import ref_s1
img=open("build/arr.bin","rb").read()
m=json.loads(open("build/arr.json",encoding="utf-8").read())
c=RV32Compiler(img, m["symbols"], m["symbols"]["main_"]["addr"])
lo=c.ram.cell(0)
# 测运行时地址 load
e=c.e
e.setc(e.reg(0),0); e.setc(e.reg(2), c.sp_init)
e.setc(e.reg(15), 0x100C8)          # a5 -> idx 50
e.setc(lo+50, 0xABCD1234)           # RAM[50]
d={"op":0x03,"rd":14,"f3":2,"rs1":15,"rs2":0,"f7":0,"word":0,"kind":"load","imm":0}
c.gen_load(d, const_addr=None)
r=ref_s1.run(e.code(), limit=50000000)
print("展开式 load: x14 =", hex(r.tapes[0][14]), " expect 0xabcd1234")
