import sys, json
sys.path.insert(0,"tools"); sys.path.insert(0,"stage3")
from rv32i_to_s1 import RV32Compiler, decode
img=open("build/arr.bin","rb").read()
m=json.loads(open("build/arr.json",encoding="utf-8").read())
c=RV32Compiler(img, m["symbols"], m["symbols"]["main_"]["addr"])
c.build_blocks(); c.scan_sp_consts()
print("块入口 sp:")
for k,v in c.blk_ent_sp.items():
    st=c.blocks[k][0]
    kinds=[decode(c.words[a])["kind"] for a in c.blocks[k][1]]
    print(f"  块{k} @0x{st:x}: {hex(v) if v else None}  kinds={kinds[:5]}")
print()
print("=> 块0 是 f()，块7 是 main_")
print("   main_(块7) 调 f(块0)：jalr 动态目标，传播停止")
print("   所以块0 的入口 sp 应从 main_ 的 sp 推，需要看 main_ 里的 addi")
