import os
import sys, os, subprocess
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "stage1"))
from bytebf import ByteBF, bytes_of, scratch
from wordops import WordOpsMixin
from runtimeops import RuntimeOpsMixin
class B(WordOpsMixin, RuntimeOpsMixin, ByteBF): pass
TMP=os.path.join(os.environ["TEMP"],"bfvmn_t"); os.makedirs(TMP,exist_ok=True)
p=os.path.join(TMP,"z.bf"); tp=os.path.join(TMP,"z.tape")
def rs(b, cells, limit="400000000"):
    open(p,"w").write(b.code())
    if os.path.exists(tp): os.remove(tp)
    with open(os.path.join(TMP,"o"),"wb") as o, open(os.path.join(TMP,"e"),"wb") as e:
        try:
            r=subprocess.run([os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "build", "bf_run.exe"),"--quiet","--max-tape","65536",
                              "--max-steps",limit,"--dump-tape",tp,p],
                             stdout=o,stderr=e,timeout=240)
        except subprocess.TimeoutExpired: return None
    if not os.path.exists(tp) or r.returncode!=0: return None
    t=open(tp,"rb").read(); return {c:t[c] for c in cells}
W=bytes_of(1,0); W2=bytes_of(2,0); W3=bytes_of(3,0)
T=[scratch(5,i) for i in range(30)]
def wv(r,W_): return sum(r[W_[j]]<<(8*j) for j in range(4))
ok=fail=0
def chk(n,c,e=""):
    global ok,fail
    if c: ok+=1
    else: fail+=1; print(f"  FAIL {n} {e}")
print("=== 32-bit runtime bitwise ===")
for a,bb in [(0xDEADBEEF,0x0F0F0F0F),(0xFFFFFFFF,0x0),(0x12345678,0x87654321),(0,0xFFFFFFFF)]:
    for kind,fn in (("and",lambda x,y:x&y),("or",lambda x,y:x|y),("xor",lambda x,y:x^y)):
        x=B(); x.w_set_const(W,a); x.w_set_const(W2,bb)
        x.w_bitop(W,W2,kind,T,scratch(5,30))
        r=rs(x,[W[0],W[1],W[2],W[3]])
        if r is None: print(f"  (err {kind} {a:#x})"); continue
        exp=fn(a,bb)&0xFFFFFFFF
        chk(f"{kind}({a:#x},{bb:#x})", wv(r,W)==exp, f"{wv(r,W):#x}!={exp:#x}")
print(f"{ok} passed, {fail} failed")


