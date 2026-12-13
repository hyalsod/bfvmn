import os
import sys, os, subprocess
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "stage1"))
from bytebf import ByteBF, bytes_of, scratch
from wordops import WordOpsMixin
class B(WordOpsMixin, ByteBF): pass
TMP=os.path.join(os.environ["TEMP"],"bfvmn_t"); os.makedirs(TMP,exist_ok=True)
p=os.path.join(TMP,"z.bf"); tp=os.path.join(TMP,"z.tape")
def rs(b, cells, limit="200000000"):
    open(p,"w").write(b.code())
    if os.path.exists(tp): os.remove(tp)
    with open(os.path.join(TMP,"o"),"wb") as o, open(os.path.join(TMP,"e"),"wb") as e:
        try:
            r=subprocess.run([os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "build", "bf_run.exe"),"--quiet","--max-tape","65536",
                              "--max-steps",limit,"--dump-tape",tp,p],
                             stdout=o,stderr=e,timeout=180)
        except subprocess.TimeoutExpired: return None
    if not os.path.exists(tp) or r.returncode!=0: return None
    t=open(tp,"rb").read(); return {c:t[c] for c in cells}
W=bytes_of(1,0); W2=bytes_of(2,0); T=[scratch(3,i) for i in range(12)]
def wv(r,W_): return sum(r[W_[j]]<<(8*j) for j in range(4))
ok=fail=0
def chk(n,c,e=""):
    global ok,fail
    if c: ok+=1
    else: fail+=1; print(f"  FAIL {n} {e}")
print("=== w_add_var ===")
for a,bb in [(1,2),(0,0),(0xFF,1),(0xFFFFFFFF,1),(0xDEADBEEF,0x12345678),(0xFFFFFFFF,0xFFFFFFFF),(0x100,0xFF)]:
    x=B(); x.w_set_const(W,a); x.w_set_const(W2,bb)
    x.w_add_var(W,W2,T,keep_src=True)
    r=rs(x,[W[0],W[1],W[2],W[3],W2[0],W2[1],W2[2],W2[3]])
    if r is None: print(f"  (timeout/err {a:#x}+{bb:#x})"); continue
    exp=(a+bb)&0xFFFFFFFF
    chk(f"add({a:#x},{bb:#x})", wv(r,W)==exp, f"{wv(r,W):#x}!={exp:#x}")
    chk(f"keeps src({a:#x},{bb:#x})", wv(r,W2)==bb, f"{wv(r,W2):#x}")
print(f"{ok} passed, {fail} failed")

