import sys, json
sys.path.insert(0,"tools"); sys.path.insert(0,"stage1"); sys.path.insert(0,"stage3")
from rv32i_to_s1 import RV32Compiler
import ref_s1
img=open("build/arr.bin","rb").read()
m=json.loads(open("build/arr.json",encoding="utf-8").read())
c=RV32Compiler(img, m["symbols"], m["symbols"]["main_"]["addr"])
# 单测：运行时地址的 store 与 load
e=c.e
e.setc(e.reg(0),0)
e.setc(e.reg(2), c.sp_init)
# a5 = 0x100C8 (即 ram idx 50), a3 = 12345
e.setc(e.reg(15), 0x100C8)
e.setc(e.reg(13), 12345)
d={"op":0x23,"rd":0,"f3":2,"rs1":15,"rs2":13,"f7":0,"word":0,"kind":"store","imm":0}
c.gen_store(d, const_addr=None)      # 强制走展开式
r=ref_s1.run(e.code(), limit=50000000)
lo=c.ram.cell(0)
print("展开式 store: RAM[50] =", hex(r.tapes[0][lo+50]), " expect 12345")
print("  RAM 非零槽:", [(i,hex(r.tapes[0][lo+i])) for i in range(c.ram.nwords) if r.tapes[0][lo+i]][:5])
