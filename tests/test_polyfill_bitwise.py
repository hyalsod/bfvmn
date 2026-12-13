import os
import sys, os, subprocess
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools")); sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "stage1"))
from s1_to_bf import translate
from ref_s1 import run as ref_run
TMP=os.path.join(os.environ["TEMP"],"bfvmn_t"); os.makedirs(TMP,exist_ok=True)
p=os.path.join(TMP,"t.bf"); opb=os.path.join(TMP,"o.bin")
def bf_run(code, inp=b"", limit="200000000"):
    open(p,"w").write(code)
    ip=os.path.join(TMP,"i.bin"); open(ip,"wb").write(inp)
    if os.path.exists(opb): os.remove(opb)
    with open(os.path.join(TMP,"e"),"wb") as e:
        try:
            r=subprocess.run([os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "build", "bf_run.exe"),"--quiet","--max-tape","200000",
                              "--max-steps",limit,"-i",ip,"-o",opb,p],
                             stdout=subprocess.DEVNULL, stderr=e, timeout=120)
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

print("=== bitwise / compare (multibyte) ===")
chk("andi all",  "k1#0xDEADBEEF\nA1#0x0F0F0F0F\n.1")
chk("ori all",   "k1#0xDEADBEEF\nO1#0x0F0F0F0F\n.1")
chk("xori all",  "k1#0xDEADBEEF\nX1#0x0F0F0F0F\n.1")
chk("and byte1", "k1#0xDEADBEEF\n>1\nA1#0x00FF0000\n<1\n.1")
chk("not",       "k1#0x00\n~1\n.1")
chk("ltu",       "k1#3\nL1#5\n.1")
chk("ltu false", "k1#7\nL1#5\n.1")
chk("lt signed", "k1#0xFFFFFFFF\nJ1#5\n.1")
chk("mul-by-add","k1#3\n[1\nk2#5\na2#0\n-1\n]1\nk2#0\n.2")
print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
