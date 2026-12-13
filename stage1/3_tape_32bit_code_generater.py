# some code from https://github.com/RacistCat/3-tape-brainfuck and https://github.com/RacistCat/32-bit-brainfuck

INIT_3_tape_origin = "rrrr>-r>+r>+r>+<l<l<l"
translation_3_tape_32bit_origin = {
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

INIT_32bit_cell = ">>>>>"
translation_32bit_cell = {
    "a": "[<<<<+<+>>>>>-]<<<<+<[>>>>>+<<<<<-]>>>>>+[<<<<<+>>>>>[-]]<<<<[>>>>+<<<<-]<-[+>>>>[<<<+<+>>>>-]<<<+<[>>>>+<<<<-]>>>>+[<<<<+>>>>[-]]<<<[>>>+<<<-]<-[+>>>[<<+<+>>>-]<<+<[>>>+<<<-]>>>+[<<<+>>>[-]]<<[>>+<<-]<-[+>>+<<]]]>>>>>",
    "m": "[<<<<+<+>>>>>-]<<<<-<[>>>>>+<<<<<-]>>>>>[<<<<<+>>>>>[-]]<<<<[>>>>+<<<<-]<-[+>>>>[<<<+<+>>>>-]<<<-<[>>>>+<<<<-]>>>>[<<<<+>>>>[-]]<<<[>>>+<<<-]<-[+>>>[<<+<+>>>-]<<-<[>>>+<<<-]>>>[<<<+>>>[-]]<<[>>+<<-]<-[+>>-<<]]]>>>>>",
    "{": "<<<<<+>>>>>[<<<<<[-]>>>>>[-<<<<+>>>>]]<<<<[->>>>+<<<<]>>>[<<<<[-]>>>>[-<<<+>>>]]<<<[->>>+<<<]>>[<<<[-]>>>[-<<+>>]]<<[->>+<<]>[<<[-]>>[->+<]]<[->+<]<-[+>>>>>",
    "}": "<<<<<+>>>>>[<<<<<[-]>>>>>[-<<<<+>>>>]]<<<<[->>>>+<<<<]>>>[<<<<[-]>>>>[-<<<+>>>]]<<<[->>>+<<<]>>[<<<[-]>>>[-<<+>>]]<<[->>+<<]>[<<[-]>>[->+<]]<[->+<]<-]>>>>>",
    "i": ",<[-]<[-]<[-]>>>",
    "o": ".",
    "r": ">>>>>>",
    "l": "<<<<<<",
}


def translate_32bit_cell(program):
    output = program
    for instr in translation_32bit_cell.keys():
        output = output.replace(instr,translation_32bit_cell[instr])
    return output

if __name__ == "__main__":
    print(f"INIT_3_tape_32bit=\"{INIT_32bit_cell + translate_32bit_cell(INIT_3_tape_origin)}\"")
    print("translation_3_tape_32bit = {")
    for key in translation_3_tape_32bit_origin.keys():
        print(f"    \"{key}\":\"{translate_32bit_cell(translation_3_tape_32bit_origin[key])}\",")
    print("}")