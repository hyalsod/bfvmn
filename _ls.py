import sys, json
sys.path.insert(0,"tools"); sys.path.insert(0,"stage1"); sys.path.insert(0,"stage3")
from rv32i_sim import RV32Sim
from rv32i_to_s1 import RV32Compiler, decode
import ref_s1
img=open("build/arr.bin","rb").read()
m=json.loads(open("build/arr.json",encoding="utf-8").read())
c=RV32Compiler(img, m["symbols"], m["symbols"]["main_"]["addr"])
c.build_blocks(); c.scan_sp_consts()
# 找出所有 load/store 的 const_addr，检查是否合理
miss=[]
for bid,(st,addrs) in enumerate(c.blocks):
    for idx,a in enumerate(addrs):
        d=decode(c.words[a])
        if d["kind"] in ("load","store"):
            ca=c.mem_addr_const(bid,idx)
            if ca is None:
                miss.append((bid,hex(a),d["kind"],d["imm"]))
print("无常量地址的访存:", miss)
print()
# 块7(main_) 和 块0(f) 的 sp
for bid in (0,7):
    print(f"块{bid} 入口 sp = {hex(c.blk_ent_sp[bid])}")
    for idx,a in enumerate(c.blocks[bid]):
        if idx>12: break
        pass
# 关键：块0 的 sp 是 0x100b0，但 main_ 帧已减 64
print()
print("main_(块7) sp=0x100c0 -> -16 =>", hex(0x100c0-16))
print("f(块0) sp 应为 main_ 的 sp - 16 = 0x100b0 ✓")
