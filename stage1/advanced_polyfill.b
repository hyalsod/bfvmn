# This is the polyfill for advanced_bf
# The polyfill can convert a 3-tape, 32-bit cell Brainfuck language into standard Brainfuck language
# some code from https:#github.com/RacistCat/3-tape-brainfuck and https:#github.com/RacistCat/32-bit-brainfuck
# Add Minus Left Right { } Input Output means 32-bit + - < > []
# r l will to the last byte of a int(also means begin at it)
# INIT
# Create head flag and first cell (full zero)
# Tmp1(int) Tmp2(int) P1(int) P2(int) P3(int) HomeFlag(byte)
# D1(int) PT1(byte) D2(int) PT2(byte) D3(int) PT3(byte) PFlag(byte)
>>>>>- #make home flag at 5
>>+ # PT1
>>+ # PT2
>>+ # PT3
<<<<<< #return home flag
#init
rrrr>-
r>+
r>+
r>+
<l<l<l
#clear
rrrr>-r>+r>+r>+<l<l<l

# +1

# raw
<<< #to P1
[-<+<+>>] #move P1 to tmp12
<<[->>+<<] #move T1 to P1 (end at T1)
>> # to P1
[- #while P1
    >>>>>- #to PT1(pt1=0 after)
    [
        +>>>>>>>-
    ]  # stop when current PT1 == 1(pt1=0 after)
    >>>>>>>+ # next(current address) PT1 ++
    <<+[-<<<<<<<+]- #return to HomeFlag
    <<< # to P1
# n_PT1 will set to 1 and else 0 after n cycles
]# we will set current PT1=1 P1=0 else_PT1=0
<[->+<]> #move T2 to P1
>>>>>-#to PT1 and minus(=255)
[+>>>>>>>-]#to where PT1=1 (PT1=0 after)
<+ # DATA +1
<+[-<<<<<<<+]- #return to HomeFlag
>>+<< # first PT1=1

# advanced
<ll #to P1
{mlalarr} #move P1 to tmp12
ll{mrrall} #move T1 to P1 (end at T1)
rr # to P1
{m #while P1
    rr>r>- #to PT1(pt1=0 after)
    [
        +r>r>>r>-
    ]  # stop when current PT1 == 1(pt1=0 after)
    r>r>>r>+ # next(current address) PT1 ++
    <l+[-<<l<l<l+]- #return to HomeFlag
    <ll # to P1
# n_PT1 will set to 1 and else 0 after n cycles
}# we will set current PT1=1 P1=0 else_PT1=0
l{mral}r #move T2 to P1
rr>r>-#to PT1 and minus(=255)
[+r>r>>r>-]#to where PT1=1 (PT1=0 after)
<a # DATA +1 OPT HERE!!!!!
l+[-<<l<l<l+]- #return to HomeFlag
r>+<l # first PT1=1 end at HomeFlag

# clear
<ll
{mlalarr}
ll{mrrall}rr
{m
    rr>r>-
    [
        +r>r>>r>-
    ]
    r>r>>r>+
    <l+[-<<l<l<l+]-
    <ll
}
l{mral}r
rr>r>-
[+r>r>>r>-]
<a
l+[-<<l<l<l+]-
r>+<l

# address
<ll opt(a/m) rr>

# 2
<l
{mllalarrr}
lll{mrrralll}rrr
{m
r>r>r>-[+r>>r>r>-]r>>r>r>+
r>>+[-<<l<l<l+]-<l}
ll{mrrall}rr
r>r>r>-[+r>>r>r>-]
<a
l<l+[-<<l<l<l+]-
r>r>+<l<l

# address
<l opt(a/m) r>

#3
<{mlllalarrrr}
llll{mrrrrallll}rrrr
{m>r>r>r>-[+>r>r>r>-]>r>r>r>+
>+[-<<l<l<l+]-<}
lll{mrrralll}rrr
>
r>r>r>-
[+>r>r>r>-]
<a
>>+[-<<l<l<l+]-
r>r>r>+<l<l<l

# address
< opt(a/m) >


#clear
#1
<ll{mlalarr}ll{mrrall}rr{mrr>r>-[+r>r>>r>-]r>r>>r>+<l+[-<<l<l<l+]-<ll}l{mral}rrr>r>-[+r>r>>r>-]<al+[-<<l<l<l+]-r>+<l
<ll{mlalarr}ll{mrrall}rr{mrr>r>-[+r>r>>r>-]r>r>>r>+<l+[-<<l<l<l+]-<ll}l{mral}rrr>r>-[+r>r>>r>-]<ml+[-<<l<l<l+]-r>+<l
<ll{mlalarr}ll{mrrall}rr{mrr>r>-[+r>r>>r>-]r>r>>r>+<l+[-<<l<l<l+]-<ll}l{mral}rrr>r>-[+r>r>>r>-]<il+[-<<l<l<l+]-r>+<l
<ll{mlalarr}ll{mrrall}rr{mrr>r>-[+r>r>>r>-]r>r>>r>+<l+[-<<l<l<l+]-<ll}l{mral}rrr>r>-[+r>r>>r>-]<ol+[-<<l<l<l+]-r>+<l
<ll{mlalarr}ll{mrrall}rr{mrr>r>-[+r>r>>r>-]r>r>>r>+<l+[-<<l<l<l+]-<ll}l{mral}rrr>r>-[+r>r>>r>-]<{l+[-<<l<l<l+]-r>+<l
<ll{mlalarr}ll{mrrall}rr{mrr>r>-[+r>r>>r>-]r>r>>r>+<l+[-<<l<l<l+]-<ll}l{mral}rrr>r>-[+r>r>>r>-]<}l+[-<<l<l<l+]-r>+<l
#2
<l{mllalarrr}lll{mrrralll}rrr{mr>r>r>-[+r>>r>r>-]r>>r>r>+r>>+[-<<l<l<l+]-<l}ll{mrrall}rrr>r>r>-[+r>>r>r>-]<al<l+[-<<l<l<l+]-r>r>+<l<l
<l{mllalarrr}lll{mrrralll}rrr{mr>r>r>-[+r>>r>r>-]r>>r>r>+r>>+[-<<l<l<l+]-<l}ll{mrrall}rrr>r>r>-[+r>>r>r>-]<ml<l+[-<<l<l<l+]-r>r>+<l<l
<l{mllalarrr}lll{mrrralll}rrr{mr>r>r>-[+r>>r>r>-]r>>r>r>+r>>+[-<<l<l<l+]-<l}ll{mrrall}rrr>r>r>-[+r>>r>r>-]<il<l+[-<<l<l<l+]-r>r>+<l<l
<l{mllalarrr}lll{mrrralll}rrr{mr>r>r>-[+r>>r>r>-]r>>r>r>+r>>+[-<<l<l<l+]-<l}ll{mrrall}rrr>r>r>-[+r>>r>r>-]<ol<l+[-<<l<l<l+]-r>r>+<l<l
<l{mllalarrr}lll{mrrralll}rrr{mr>r>r>-[+r>>r>r>-]r>>r>r>+r>>+[-<<l<l<l+]-<l}ll{mrrall}rrr>r>r>-[+r>>r>r>-]<{l<l+[-<<l<l<l+]-r>r>+<l<l
<l{mllalarrr}lll{mrrralll}rrr{mr>r>r>-[+r>>r>r>-]r>>r>r>+r>>+[-<<l<l<l+]-<l}ll{mrrall}rrr>r>r>-[+r>>r>r>-]<}l<l+[-<<l<l<l+]-r>r>+<l<l
#3
<{mlllalarrrr}llll{mrrrrallll}rrrr{m>r>r>r>-[+>r>r>r>-]>r>r>r>+>+[-<<l<l<l+]-<}lll{mrrralll}rrr>r>r>r>-[+>r>r>r>-]<a>>+[-<<l<l<l+]-r>r>r>+<l<l<l
<{mlllalarrrr}llll{mrrrrallll}rrrr{m>r>r>r>-[+>r>r>r>-]>r>r>r>+>+[-<<l<l<l+]-<}lll{mrrralll}rrr>r>r>r>-[+>r>r>r>-]<m>>+[-<<l<l<l+]-r>r>r>+<l<l<l
<{mlllalarrrr}llll{mrrrrallll}rrrr{m>r>r>r>-[+>r>r>r>-]>r>r>r>+>+[-<<l<l<l+]-<}lll{mrrralll}rrr>r>r>r>-[+>r>r>r>-]<i>>+[-<<l<l<l+]-r>r>r>+<l<l<l
<{mlllalarrrr}llll{mrrrrallll}rrrr{m>r>r>r>-[+>r>r>r>-]>r>r>r>+>+[-<<l<l<l+]-<}lll{mrrralll}rrr>r>r>r>-[+>r>r>r>-]<o>>+[-<<l<l<l+]-r>r>r>+<l<l<l
<{mlllalarrrr}llll{mrrrrallll}rrrr{m>r>r>r>-[+>r>r>r>-]>r>r>r>+>+[-<<l<l<l+]-<}lll{mrrralll}rrr>r>r>r>-[+>r>r>r>-]<{>>+[-<<l<l<l+]-r>r>r>+<l<l<l
<{mlllalarrrr}llll{mrrrrallll}rrrr{m>r>r>r>-[+>r>r>r>-]>r>r>r>+>+[-<<l<l<l+]-<}lll{mrrralll}rrr>r>r>r>-[+>r>r>r>-]<}>>+[-<<l<l<l+]-r>r>r>+<l<l<l

translation_3_tape_32bit = {
    "+1": "<ll{mlalarr}ll{mrrall}rr{mrr>r>-[+r>r>>r>-]r>r>>r>+<l+[-<<l<l<l+]-<ll}l{mral}rrr>r>-[+r>r>>r>-]<al+[-<<l<l<l+]-r>+<l",
    "-1": "<ll{mlalarr}ll{mrrall}rr{mrr>r>-[+r>r>>r>-]r>r>>r>+<l+[-<<l<l<l+]-<ll}l{mral}rrr>r>-[+r>r>>r>-]<ml+[-<<l<l<l+]-r>+<l",
    ",1": "<ll{mlalarr}ll{mrrall}rr{mrr>r>-[+r>r>>r>-]r>r>>r>+<l+[-<<l<l<l+]-<ll}l{mral}rrr>r>-[+r>r>>r>-]<il+[-<<l<l<l+]-r>+<l",
    ".1": "<ll{mlalarr}ll{mrrall}rr{mrr>r>-[+r>r>>r>-]r>r>>r>+<l+[-<<l<l<l+]-<ll}l{mral}rrr>r>-[+r>r>>r>-]<ol+[-<<l<l<l+]-r>+<l",
    "[1": "<ll{mlalarr}ll{mrrall}rr{mrr>r>-[+r>r>>r>-]r>r>>r>+<l+[-<<l<l<l+]-<ll}l{mral}rrr>r>-[+r>r>>r>-]<{l+[-<<l<l<l+]-r>+<l",
    "]1": "<ll{mlalarr}ll{mrrall}rr{mrr>r>-[+r>r>>r>-]r>r>>r>+<l+[-<<l<l<l+]-<ll}l{mral}rrr>r>-[+r>r>>r>-]<}l+[-<<l<l<l+]-r>+<l",
    "<1": "<llmrr>",
    ">1": "<llarr>",
    # tape 1 instructions
    "+2": "<l{mllalarrr}lll{mrrralll}rrr{mr>r>r>-[+r>>r>r>-]r>>r>r>+r>>+[-<<l<l<l+]-<l}ll{mrrall}rrr>r>r>-[+r>>r>r>-]<al<l+[-<<l<l<l+]-r>r>+<l<l",
    "-2": "<l{mllalarrr}lll{mrrralll}rrr{mr>r>r>-[+r>>r>r>-]r>>r>r>+r>>+[-<<l<l<l+]-<l}ll{mrrall}rrr>r>r>-[+r>>r>r>-]<ml<l+[-<<l<l<l+]-r>r>+<l<l",
    ",2": "<l{mllalarrr}lll{mrrralll}rrr{mr>r>r>-[+r>>r>r>-]r>>r>r>+r>>+[-<<l<l<l+]-<l}ll{mrrall}rrr>r>r>-[+r>>r>r>-]<il<l+[-<<l<l<l+]-r>r>+<l<l",
    ".2": "<l{mllalarrr}lll{mrrralll}rrr{mr>r>r>-[+r>>r>r>-]r>>r>r>+r>>+[-<<l<l<l+]-<l}ll{mrrall}rrr>r>r>-[+r>>r>r>-]<ol<l+[-<<l<l<l+]-r>r>+<l<l",
    "[2": "<l{mllalarrr}lll{mrrralll}rrr{mr>r>r>-[+r>>r>r>-]r>>r>r>+r>>+[-<<l<l<l+]-<l}ll{mrrall}rrr>r>r>-[+r>>r>r>-]<{l<l+[-<<l<l<l+]-r>r>+<l<l",
    "]2": "<l{mllalarrr}lll{mrrralll}rrr{mr>r>r>-[+r>>r>r>-]r>>r>r>+r>>+[-<<l<l<l+]-<l}ll{mrrall}rrr>r>r>-[+r>>r>r>-]<}l<l+[-<<l<l<l+]-r>r>+<l<l",
    "<2": "<lmr>",
    ">2": "<lar>",
    # tape 2 instructions
    "+3": "<{mlllalarrrr}llll{mrrrrallll}rrrr{m>r>r>r>-[+>r>r>r>-]>r>r>r>+>+[-<<l<l<l+]-<}lll{mrrralll}rrr>r>r>r>-[+>r>r>r>-]<a>>+[-<<l<l<l+]-r>r>r>+<l<l<l",
    "-3": "<{mlllalarrrr}llll{mrrrrallll}rrrr{m>r>r>r>-[+>r>r>r>-]>r>r>r>+>+[-<<l<l<l+]-<}lll{mrrralll}rrr>r>r>r>-[+>r>r>r>-]<m>>+[-<<l<l<l+]-r>r>r>+<l<l<l",
    ",3": "<{mlllalarrrr}llll{mrrrrallll}rrrr{m>r>r>r>-[+>r>r>r>-]>r>r>r>+>+[-<<l<l<l+]-<}lll{mrrralll}rrr>r>r>r>-[+>r>r>r>-]<i>>+[-<<l<l<l+]-r>r>r>+<l<l<l",
    ".3": "<{mlllalarrrr}llll{mrrrrallll}rrrr{m>r>r>r>-[+>r>r>r>-]>r>r>r>+>+[-<<l<l<l+]-<}lll{mrrralll}rrr>r>r>r>-[+>r>r>r>-]<o>>+[-<<l<l<l+]-r>r>r>+<l<l<l",
    "[3": "<{mlllalarrrr}llll{mrrrrallll}rrrr{m>r>r>r>-[+>r>r>r>-]>r>r>r>+>+[-<<l<l<l+]-<}lll{mrrralll}rrr>r>r>r>-[+>r>r>r>-]<{>>+[-<<l<l<l+]-r>r>r>+<l<l<l",
    "]3": "<{mlllalarrrr}llll{mrrrrallll}rrrr{m>r>r>r>-[+>r>r>r>-]>r>r>r>+>+[-<<l<l<l+]-<}lll{mrrralll}rrr>r>r>r>-[+>r>r>r>-]<}>>+[-<<l<l<l+]-r>r>r>+<l<l<l",
    "<3": "<m>",
    ">3": "<a>",
    # tape 3 instructions
}