import os
import sys, os, subprocess
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "stage1"))
from bytebf import ByteBF, bytes_of, scratch
TMP=os.path.join(os.environ["TEMP"],"bfvmn_t"); os.makedirs(TMP,exist_ok=True)
p=os.path.join(TMP,"z.bf"); tp=os.path.join(TMP,"z.tape")
def rs(b, cells, limit="400000000"):
    open(p,"w").write(b.code())
    if os.path.exists(tp): os.remove(tp)
    with open(os.path.join(TMP,"o"),"wb") as o, open(os.path.join(TMP,"e"),"wb") as e:
        r=subprocess.run([os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "build", "bf_run.exe"),"--quiet","--max-tape","65536",
                          "--max-steps",limit,"--dump-tape",tp,p],
                         stdout=o,stderr=e,timeout=240)
    if not os.path.exists(tp) or r.returncode!=0: return None
    t=open(tp,"rb").read(); return {c:t[c] for c in cells}
W=bytes_of(1,0); T=[scratch(1,i) for i in range(10)]

# How expensive is the cheapest possible 32-bit inc, measured end-to-end?
print("=== verify w_inc correctness at boundaries ===")
ok=fail=0
def chk(n,c,e=""):
    global ok,fail
    if c: ok+=1
    else: fail+=1; print(f"  FAIL {n} {e}")
for val in (0,1,0xFF,0x100,0xFFFF,0xFFFFFF,0xFFFFFFFF):
    b=ByteBF(); b.w_set_const(W,val); b.w_inc(W,T)
    r=rs(b,[W[0],W[1],W[2],W[3]])
    got=sum(r[W[j]]<<(8*j) for j in range(4)) if r else None
    chk(f"inc({val:#x})", got==((val+1)&0xFFFFFFFF), f"{got if got is None else hex(got)}")
print(f"{ok} passed, {fail} failed")
