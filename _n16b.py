import sys, json
sys.path.insert(0,"tools"); sys.path.insert(0,"stage1"); sys.path.insert(0,"stage3")
from rv32i_to_s1 import RV32Compiler
import ref_s1
img=open("build/arr.bin","rb").read()
m=json.loads(open("build/arr.json",encoding="utf-8").read())
c=RV32Compiler(img, m["symbols"], m["symbols"]["main_"]["addr"])
s1=c.gen()
ins=ref_s1.parse(s1)
# pc=60 附近是什么
for i in range(50,75):
    it=ins[i]
    print(i, it.op, "t%d"%(it.tape+1), it.arg, it.form)
