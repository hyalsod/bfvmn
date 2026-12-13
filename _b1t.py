import sys, json
sys.path.insert(0,"tools"); sys.path.insert(0,"stage1"); sys.path.insert(0,"stage3")
from rv32i_to_s1 import RV32Compiler, decode
import ref_s1
img=open("build/arr.bin","rb").read()
m=json.loads(open("build/arr.json",encoding="utf-8").read())
c=RV32Compiler(img, m["symbols"], m["symbols"]["main_"]["addr"])
c.build_blocks(); c.scan_sp_consts()
# 手工设置块1 入口状态，逐条执行到 sw
e=c.e
e.setc(e.reg(0),0); e.setc(e.reg(2), 0x10070); e.setc(e.reg(8), 0x100b0)
e.setc(e.reg(12), 0)      # i=0
e.setc(e.reg(10), 5)      # n=5
# RAM: s0-20 = i (idx (0x100b0-20-0x10000)/4=... )
# 简单：直接跑块1第一条 load
addrs=c.blocks[1]
for idx,a in enumerate(addrs[:5]):
    d=decode(c.words[a])
    if d["kind"]=="load": c.gen_load(d, const_addr=c.mem_addr_const(1,idx))
    elif d["kind"]=="store": c.gen_store(d, const_addr=c.mem_addr_const(1,idx))
    elif d["kind"]=="imm": c.gen_op_imm(d,a)
    elif d["kind"]=="reg": c.gen_op_reg(d,a)
r=ref_s1.run(e.code(), limit=50000000)
T=r.tapes[0]
print("x14 =", T[14], " x15 =", T[15], " x13 =", T[13])
print("expect: x14 = i*... 需看 RAM")
