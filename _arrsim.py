import sys, json
sys.path.insert(0,"tools"); sys.path.insert(0,"stage1"); sys.path.insert(0,"stage3")
from rv32i_sim import RV32Sim
from rv32i_to_s1 import RV32Compiler
import ref_s1
img=open("build/arr.bin","rb").read()
m=json.loads(open("build/arr.json",encoding="utf-8").read())
c=RV32Compiler(img, m["symbols"], m["symbols"]["main_"]["addr"])
c.build_blocks(); c.scan_sp_consts()
# 模拟器：记录每个 store 的地址和值
class S(RV32Sim):
    def __init__(s,*a,**k): super().__init__(*a,**k); s.st=[]
    def st32(s,a,v):
        s.st.append((a,v&0xFFFFFFFF)); super().st32(a,v)
sim=S(img, mem_size=0x20000)
sim.run(m["symbols"]["main_"]["addr"], 2000000, sp=c.sp_init)
print("模拟器 store 序列:")
for a,v in sim.st[:16]:
    print(f"  addr=0x{a:x} idx={(a-c.ram_base)//4 if a>=c.ram_base else 'BSS'} val=0x{v:08x}")
print("x10 =", sim.x[10])
