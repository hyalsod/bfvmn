import sys, json
sys.path.insert(0,"tools"); sys.path.insert(0,"stage1"); sys.path.insert(0,"stage3")
from rv32i_to_s1 import RV32Compiler
img=open("build/arr.bin","rb").read()
m=json.loads(open("build/arr.json",encoding="utf-8").read())
c=RV32Compiler(img, m["symbols"], m["symbols"]["main_"]["addr"])
c.build_blocks()
print("entry addr:", hex(c.entry), " => block", c.block_of(c.entry))
s1=c.gen()
print("gen() 前 5 行:")
for l in s1.splitlines()[:6]: print("  ", l)
print()
print("=> init NEXT 用的是 block_of(entry) 还是 entry 地址?")
