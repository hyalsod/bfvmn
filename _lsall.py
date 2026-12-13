import sys, json
sys.path.insert(0,"tools"); sys.path.insert(0,"stage1"); sys.path.insert(0,"stage3")
from rv32i_to_s1 import RV32Compiler, decode
import ref_s1
img=open("build/arr.bin","rb").read()
m=json.loads(open("build/arr.json",encoding="utf-8").read())
c=RV32Compiler(img, m["symbols"], m["symbols"]["main_"]["addr"])
c.build_blocks(); c.scan_sp_consts()
# 列出所有访存的 const_addr
for bid,(st,addrs) in enumerate(c.blocks):
    for idx,a in enumerate(addrs):
        d=decode(c.words[a])
        if d["kind"] in ("load","store"):
            ca=c.mem_addr_const(bid,idx)
            wi=(ca-c.ram_base)//4 if ca else None
            print(f"块{bid} 0x{a:x} {d['kind']:5s} imm={d['imm']:4d} addr={hex(ca) if ca else None} idx={wi} rs2=x{d['rs2']}")
