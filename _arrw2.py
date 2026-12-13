import sys, json
sys.path.insert(0,"tools"); sys.path.insert(0,"stage1"); sys.path.insert(0,"stage3")
from rv32i_to_s1 import RV32Compiler
import ref_s1
img=open("build/arr.bin","rb").read()
m=json.loads(open("build/arr.json",encoding="utf-8").read())
c=RV32Compiler(img, m["symbols"], m["symbols"]["main_"]["addr"])
print("ram base cell:", c.ram.cell(0))
s1=c.gen()
r=ref_s1.run(s1, limit=20000000)
T=r.tapes[0]
lo=c.ram.cell(0)
print("RAM 非零:", [(i, T[lo+i]) for i in range(c.ram.nwords) if T[lo+i]][:12])
print("x10 =", T[10])
