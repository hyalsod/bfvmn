import os
import sys, os, subprocess
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools")); sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "stage1"))
from s1_to_bf import translate
from ref_s1 import run as ref_run
TMP=os.path.join(os.environ["TEMP"],"bfvmn_t"); os.makedirs(TMP,exist_ok=True)
p=os.path.join(TMP,"t.bf"); opb=os.path.join(TMP,"o.bin")
def bf_run(code, inp=b"", limit="60000000"):
    open(p,"w").write(code)
    ip=os.path.join(TMP,"i.bin"); open(ip,"wb").write(inp)
    if os.path.exists(opb): os.remove(opb)
    with open(os.path.join(TMP,"e"),"wb") as e:
        try:
            r=subprocess.run([os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "build", "bf_run.exe"),"--quiet","--max-tape","200000",
                              "--max-steps",limit,"-i",ip,"-o",opb,p],
                             stdout=subprocess.DEVNULL, stderr=e, timeout=60)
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
    else:
        fail+=1; print(f"  FAIL {name}: exp={exp!r} got={got!r} {err or ''}")

print("=== differential tests (corrected) ===")
chk("out","k1#65\n.1")
chk("inc","k1#0\n+1\n.1")
chk("inc5","k1#0\n+1\n+1\n+1\n+1\n+1\n.1")
chk("wrap","k1#255\n+1\n.1")
chk("dec","k1#1\n-1\n.1")
chk("clear","k1#7\nz1\n.1")
chk("byte0","k1#0x12345678\n.1")
chk("move",  "k1#1\n>1\nk1#2\n.1")
chk("move2", "k1#1\n>1\nk1#2\n<1\n.1")
chk("tape2", "k2#9\n.2")
chk("loop0", "k1#0\n[1\nk2#65\n.2\n]1\nk2#66\n.2")
chk("loop3", "k1#3\n[1\nk2#88\n.2\n-1\n]1")
chk("loop_ci", "k1#3\n[1\nk2#88\n.2\nb1#1\n]1")
chk("addc",  "k1#5\na1#3\n.1")
chk("subc",  "k1#5\nb1#3\n.1")
chk("andi",  "k1#0xF0\nA1#0x3C\n.1")
chk("ori",   "k1#0xF0\nO1#0x0F\n.1")
chk("xori",  "k1#0xFF\nX1#0x0F\n.1")
chk("not",   "k1#0\n~1\n.1")
chk("io",    "k1#0\n,1\n.1\n,1\n.1", b"Hi")
print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
