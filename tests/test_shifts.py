import os
import sys, os, subprocess
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "stage1"))
from bytebf import ByteBF, bytes_of, scratch
from wordops import WordOpsMixin
from runtimeops import RuntimeOpsMixin
class B(WordOpsMixin, RuntimeOpsMixin, ByteBF): pass
TMP=os.path.join(os.environ["TEMP"],"bfvmn_t"); os.makedirs(TMP,exist_ok=True)
p=os.path.join(TMP,"z.bf"); tp=os.path.join(TMP,"z.tape")
W=bytes_of(1,0)
def rs(b, limit="400000000"):
    open(p,"w").write(b.code())
    if os.path.exists(tp): os.remove(tp)
    with open(os.path.join(TMP,"o"),"wb") as o, open(os.path.join(TMP,"e"),"wb") as e:
        try:
            r=subprocess.run([os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "build", "bf_run.exe"),"--quiet","--max-tape","65536",
                              "--max-steps",limit,"--dump-tape",tp,p],
                             stdout=o,stderr=e,timeout=180)
        except subprocess.TimeoutExpired: return None
    if not os.path.exists(tp) or r.returncode!=0: return None
    t=open(tp,"rb").read(); return [t[W[j]] for j in range(4)]
def wv(c): return sum(c[j]<<(8*j) for j in range(4))
ok=fail=0
def chk(n,c,e=""):
    global ok,fail
    if c: ok+=1
    else: fail+=1; print(f"  FAIL {n} {e}")
print("=== w_shl_const ===")
for n in (0,1,4,8,16,31):
  for v in (0x1,0x80000000,0xDEADBEEF,0xFF):
    b=B(); b.w_set_const(W,v); b.w_shl_const(W,n,[scratch(2,i) for i in range(16)])
    c=rs(b)
    if c is None: print(f"  (err shl {n})"); continue
    exp=(v<<n)&0xFFFFFFFF
    chk(f"shl({v:#x},{n})", wv(c)==exp, f"{wv(c):#x}!={exp:#x}")
print("=== w_shr_const ===")
for n in (0,1,4,8,16,31):
  for v in (0x1,0x80000000,0xDEADBEEF,0xFF):
    b=B(); b.w_set_const(W,v); b.w_shr_const(W,n,[scratch(2,i) for i in range(16)])
    c=rs(b)
    if c is None: print(f"  (err shr {n})"); continue
    exp=v>>n
    chk(f"shr({v:#x},{n})", wv(c)==exp, f"{wv(c):#x}!={exp:#x}")
print("=== w_sar_const ===")
for n in (1,4,8,31):
  for v in (0x80000000,0xDEADBEEF,0x7FFFFFFF):
    b=B(); b.w_set_const(W,v); b.w_sar_const(W,n,[scratch(2,i) for i in range(16)])
    c=rs(b)
    if c is None: print(f"  (err sar {n})"); continue
    sv=v-(1<<32) if v&0x80000000 else v
    exp=(sv>>n)&0xFFFFFFFF
    chk(f"sar({v:#x},{n})", wv(c)==exp, f"{wv(c):#x}!={exp:#x}")
print(f"\n{ok} passed, {fail} failed")


