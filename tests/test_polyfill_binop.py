import os
import sys, os, subprocess
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools")); sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "stage1"))
from s1_to_bf import translate
from ref_s1 import run as ref_run
TMP=os.path.join(os.environ["TEMP"],"bfvmn_t"); os.makedirs(TMP,exist_ok=True)
p=os.path.join(TMP,"t.bf"); opb=os.path.join(TMP,"o.bin")
def bf_run(code, inp=b"", limit="2000000000"):
    open(p,"w").write(code)
    ip=os.path.join(TMP,"i.bin"); open(ip,"wb").write(inp)
    if os.path.exists(opb): os.remove(opb)
    with open(os.path.join(TMP,"e"),"wb") as e:
        try:
            r=subprocess.run([os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "build", "bf_run.exe"),"--quiet","--max-tape","300000",
                              "--max-steps",limit,"-i",ip,"-o",opb,p],
                             stdout=subprocess.DEVNULL, stderr=e, timeout=200)
        except subprocess.TimeoutExpired: return None,"TIMEOUT"
    if r.returncode!=0: return None,"rc=%d"%r.returncode
    return (open(opb,"rb").read() if os.path.exists(opb) else b""),None
ok=fail=0
def chk(name,prog,inp=b""):
    global ok,fail
    try: exp=ref_run(prog,inp).out
    except Exception as ex: print(f"  (ref err {name}: {ex})"); return
    code=translate(prog); got,err=bf_run(code,inp)
    if got==exp: ok+=1
    else: fail+=1; print(f"  FAIL {name}: exp={exp!r} got={got!r} {err or ''}")

print("=== two-operand (runtime) ops ===")
chk("q add", "k1#7\n>1\nk1#5\n<1\nq1\n.1")
chk("r sub", "k1#9\n>1\nk1#4\n<1\nr1\n.1")
chk("and",   "k1#0xF0\n>1\nk1#0x3C\n<1\n&1\n.1")
chk("or",    "k1#0xF0\n>1\nk1#0x0F\n<1\n|1\n.1")
chk("xor",   "k1#0xFF\n>1\nk1#0x0F\n<1\n^1\n.1")
chk("copy",  "k1#42\n>1\nk1#7\n<1\nc1\n.1")
chk("write", "k1#42\n>1\nk1#7\n<1\nw1\n.1")
chk("swap",  "k1#1\n>1\nk1#2\n<1\nx1\n.1")
chk("add wrap","k1#255\n>1\nk1#1\n<1\nq1\n.1")
print("=== shifts ===")
chk("shl4", "k1#1\nG1#4\n.1")
chk("shr4", "k1#0x80\nH1#4\n.1")
chk("sar4", "k1#0x80\nI1#4\n.1")
print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
