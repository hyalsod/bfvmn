import sys, json
sys.path.insert(0,"tools"); sys.path.insert(0,"stage1"); sys.path.insert(0,"stage3")
from rv32i_sim import RV32Sim
from rv32i_to_s1 import RV32Compiler
import ref_s1
img=open("build/arr.bin","rb").read()
m=json.loads(open("build/arr.json",encoding="utf-8").read())
c=RV32Compiler(img, m["symbols"], m["symbols"]["main_"]["addr"])
c.build_blocks(); c.scan_sp_consts()
print("块入口 sp:", {k:(hex(v) if v else None) for k,v in c.blk_ent_sp.items()})
print("sp_init:", hex(c.sp_init))
print("RAM:", c.ram.cell(0), "..", c.ram.cell(c.ram.nwords-1))
# 模拟器真值
sim=RV32Sim(img, mem_size=0x20000)
try:
    sim.run(m["symbols"]["main_"]["addr"], 2000000, sp=c.sp_init)
    print("模拟器 x10 =", sim.x[10], "expect 30")
except Exception as e:
    print("sim err:", e)
# stage1
s1=c.gen()
r=ref_s1.run(s1, limit=3000000)
print("stage1 x10 =", r.tapes[0][10])
