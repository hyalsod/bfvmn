import sys, json
sys.path.insert(0,"tools"); sys.path.insert(0,"stage1"); sys.path.insert(0,"stage3")
from rv32i_sim import RV32Sim
from rv32i_to_s1 import RV32Compiler, decode
import ref_s1
img=open("build/arr.bin","rb").read()
m=json.loads(open("build/arr.json",encoding="utf-8").read())
c=RV32Compiler(img, m["symbols"], m["symbols"]["main_"]["addr"])
c.build_blocks(); c.scan_sp_consts()
# 全程序 stage1 执行，用 NEXT 追踪块序列
s1=c.gen()
ins=ref_s1.parse(s1)
TA=[[0]*(1<<18) for _ in range(3)]; P=[0,0,0]; pc=0; steps=0
def stp():
    global pc,steps
    it=ins[pc]; op,t=it.op,it.tape; tp=TA[t]; pp=P[t]; steps+=1
    if op=="k": tp[pp]=it.arg
    elif op=="c": tp[pp]=tp[it.arg]
    elif op=="w": tp[it.arg]=tp[pp]
    elif op=="X": tp[pp]^=it.arg
    elif op=="L": tp[pp]=1 if tp[pp]<it.arg else 0
    elif op=="A": tp[pp]&=it.arg
    elif op=="O": tp[pp]|=it.arg
    elif op=="a": tp[pp]=(tp[pp]+it.arg)&0xFFFFFFFF
    elif op=="q": tp[pp]=(tp[pp]+tp[it.arg])&0xFFFFFFFF
    elif op=="r": tp[pp]=(tp[pp]-tp[it.arg])&0xFFFFFFFF
    elif op=="s": tp[pp]=1 if tp[pp]<tp[it.arg] else 0
    elif op=="t": tp[pp]=1 if tp[pp]<tp[it.arg] else 0
    elif op==">": P[t]+=1
    elif op=="<": P[t]-=1
    elif op=="z": tp[pp]=0
    elif op=="~": tp[pp]=(~tp[pp])&0xFFFFFFFF
    elif op=="G": tp[pp]=(tp[pp]<<it.arg)&0xFFFFFFFF
    elif op=="H": tp[pp]=tp[pp]>>it.arg
    elif op=="I":
        v=tp[pp]; v=v-(1<<32) if v&0x80000000 else v; tp[pp]=(v>>it.arg)&0xFFFFFFFF
    elif op=="*": tp[pp]=(tp[pp]*tp[it.arg])&0xFFFFFFFF
    elif op=="[": 
        if tp[pp]==0: pc=it.match
    elif op=="]":
        if tp[pp]!=0: pc=it.match
    pc+=1
seq=[]; last=-1
while steps<5000000 and pc<len(ins):
    stp()
    n=TA[0][48]
    if n!=last: seq.append((steps,n)); last=n
print("NEXT 序列（前 20）:", seq[:20])
print("总步数:", steps, " x10 =", hex(TA[0][10]))
# RAM 内容
lo=c.ram.cell(0)
print("RAM 非零:", [(i-lo, TA[0][lo+i]) for i in range(c.ram.nwords) if TA[0][lo+i]][:12])
