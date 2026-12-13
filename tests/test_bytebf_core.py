import os
import sys, os, subprocess
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "stage1"))
from bytebf import ByteBF, bytes_of, scratch
TMP=os.path.join(os.environ["TEMP"],"bfvmn_t"); os.makedirs(TMP,exist_ok=True)
p=os.path.join(TMP,"z.bf"); tp=os.path.join(TMP,"z.tape")
def rs(b, cells, limit="300000000"):
    open(p,"w").write(b.code())
    if os.path.exists(tp): os.remove(tp)
    with open(os.path.join(TMP,"o"),"wb") as o, open(os.path.join(TMP,"e"),"wb") as e:
        r=subprocess.run([os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "build", "bf_run.exe"),"--quiet","--max-tape","65536",
                          "--max-steps",limit,"--dump-tape",tp,p],
                         stdout=o,stderr=e,timeout=180)
    if not os.path.exists(tp) or r.returncode!=0: return None
    t=open(tp,"rb").read(); return {c:t[c] for c in cells}
W=bytes_of(1,0); T=[scratch(1,i) for i in range(10)]
ok=fail=0
def chk(n,c,e=""):
    global ok,fail
    if c: ok+=1
    else: fail+=1; print(f"  FAIL {n} {e}")
def wv(r): return sum(r[W[j]]<<(8*j) for j in range(4))
print("=== ge_const ===")
for a,k in ((0,0),(0,1),(1,0),(1,1),(255,255),(255,0),(128,128),(127,128)):
    b=ByteBF(); b.setv(10,a); b.ge_const(10,k,20,T)
    r=rs(b,[10,20]); chk(f"ge({a},{k})", r and r[20]==(1 if a>=k else 0), r and r[20])
print("=== w_add_const ===")
for val,add in [(0xFFFFFFFF,0xFFFFFFFF),(0xFFFFFFFF,1),(0xFFFF,1),(0xDEADBEEF,0x12345678),
                (0,0),(0x12345678,0x87654321),(0xFF00FF00,0x00FF00FF),(0x00FF00FF,0x00FF00FF)]:
    b=ByteBF(); b.w_set_const(W,val); b.w_add_const(W,add,T)
    r=rs(b,[W[0],W[1],W[2],W[3]])
    exp=(val+add)&0xFFFFFFFF; g=wv(r) if r else None
    chk(f"add({val:#010x},{add:#010x})", g==exp, f"{g if g is None else hex(g)}!={hex(exp)}")
print(f"\n{ok} passed, {fail} failed")
