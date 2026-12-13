// bf_3tape_debugger.c
// 三磁带 Brainfuck 变体调试器 (ncurses 界面)
//
// 规范:
// - 三条磁带 (1,2,3), 每个单元 32 位无符号整数 (模 2^32 环绕)
// - 指针只能 >= 0, <N 在指针为 0 时触发错误
// - 指令格式: 操作符 + 磁带编号 (1/2/3), 例如 +1 >2 [3
// - 输入 ,N: 读取一个字节存入低 8 位, 高 24 位清零
// - 输出 .N: 将当前单元低 8 位作为 ASCII 输出
//
// 构建: gcc -std=c99 -O2 bf_3tape_debugger.c -lncurses -o bf3dbg
// 运行: ./bf3dbg program.bf [input.txt]

#define _POSIX_C_SOURCE 200809L

#include <ctype.h>
#include <inttypes.h>
#include <ncurses.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#ifndef ACS_LLCORNER
#define ACS_LLCORNER '+'
#define ACS_LRCORNER '+'
#define ACS_ULCORNER '+'
#define ACS_URCORNER '+'
#define ACS_HLINE '-'
#define ACS_VLINE '|'
#endif

#define INITIAL_TAPE_CAP 1024
#define DEFAULT_STEPS_PER_FRAME 5000
#define MIN_STEPS_PER_FRAME 1
#define MAX_STEPS_PER_FRAME 100000000
#define OUTPUT_MAX_BYTES 65536

/* ---------- 输出缓冲区 (保持不变) ---------- */
typedef struct {
    char *buf;
    size_t len;
    size_t cap;
    int truncated;
} OutputBuffer;

/* ---------- 指令 ---------- */
typedef struct {
    char op;   /* > < + - [ ] . , */
    int  tape; /* 1, 2, 3 */
} Instr;

typedef struct {
    Instr   *code;
    size_t   len;
    size_t  *jump;      /* 匹配的跳转指令索引 */
    uint64_t *heat;     /* 执行计数 */
} Program;

/* ---------- 单条磁带 ---------- */
typedef struct {
    uint32_t *cells;
    size_t    cap;
    size_t    ptr;          /* 始终 >= 0 */
    size_t    min_used;
    size_t    max_used;
} TapeOne;

typedef struct {
    TapeOne tapes[3];       /* 索引 0,1,2 对应磁带 1,2,3 */
} Tapes;

/* ---------- 虚拟机 ---------- */
typedef struct {
    Program     prog;
    Tapes       tapes;
    OutputBuffer out;

    char   *input_buf;
    size_t  input_len;
    size_t  input_pos;
    int     input_mode;

    size_t   ip;            /* 指令索引 */
    uint64_t steps;
    int      paused;
    int      quit;
    int      finished;
    int      error;         /* 运行时错误 */
    char     error_msg[128];

    int      show_help;
    int      browse_focus;  /* 0 源代码, 1 内存 */
    long long code_scroll;  /* 源代码滚动行 */
    long long mem_scroll;   /* 当前磁带内存滚动起始索引 */
    int      hex_mode;
    int      pad_zero;
    int      display_tape;  /* 当前显示的磁带 (0,1,2) */
    unsigned steps_per_frame;
} VM;

/* ---------- 工具函数 ---------- */
static void end_curses_if_needed(void) {
    endwin();
}

static void fatal(const char *msg) {
    end_curses_if_needed();
    fprintf(stderr, "Error: %s\n", msg);
    exit(1);
}

static void *xmalloc(size_t n) {
    void *p = malloc(n);
    if (!p && n) fatal("out of memory");
    return p;
}

static void *xcalloc(size_t n, size_t s) {
    void *p = calloc(n, s);
    if (!p && n && s) fatal("out of memory");
    return p;
}

static char *read_file_all(const char *path, size_t *out_len) {
    FILE *fp = fopen(path, "rb");
    if (!fp) { perror(path); exit(1); }
    if (fseek(fp, 0, SEEK_END) != 0) { perror("fseek"); fclose(fp); exit(1); }
    long sz = ftell(fp);
    if (sz < 0) { perror("ftell"); fclose(fp); exit(1); }
    rewind(fp);
    char *buf = (char *)xmalloc((size_t)sz + 1);
    size_t rd = fread(buf, 1, (size_t)sz, fp);
    fclose(fp);
    buf[rd] = '\0';
    if (out_len) *out_len = rd;
    return buf;
}

/* 解析三磁带 Brainfuck 源代码，提取指令序列 */
static void parse_3tape_program(const char *src, size_t src_len, Program *prog) {
    /* 第一遍：统计指令数 */
    size_t count = 0;
    for (size_t i = 0; i < src_len; ++i) {
        char c = src[i];
        if (c == '>' || c == '<' || c == '+' || c == '-' ||
            c == '.' || c == ',' || c == '[' || c == ']') {
            if (i + 1 >= src_len) {
                fatal("操作符后缺少磁带编号");
            }
            char next = src[i+1];
            if (next < '1' || next > '3') {
                fatal("磁带编号必须是 1,2,3");
            }
            count++;
            i++; /* 跳过数字 */
        }
        /* 其他字符一律忽略 (注释/空白) */
    }

    prog->code = (Instr *)xmalloc(sizeof(Instr) * count);
    prog->len = count;
    prog->heat = (uint64_t *)xcalloc(count, sizeof(uint64_t));
    prog->jump = (size_t *)xmalloc(sizeof(size_t) * count);

    /* 第二遍：填充指令 */
    size_t idx = 0;
    for (size_t i = 0; i < src_len; ++i) {
        char c = src[i];
        if (c == '>' || c == '<' || c == '+' || c == '-' ||
            c == '.' || c == ',' || c == '[' || c == ']') {
            int tape_num = src[i+1] - '0';  /* 1,2,3 */
            prog->code[idx].op = c;
            prog->code[idx].tape = tape_num;
            idx++;
            i++;
        }
    }

    /* 计算跳转表 */
    typedef struct { size_t pos; int tape; } StackItem;
    StackItem *stack = (StackItem *)xmalloc(sizeof(StackItem) * count);
    size_t sp = 0;
    for (size_t i = 0; i < count; ++i) {
        Instr *ins = &prog->code[i];
        if (ins->op == '[') {
            stack[sp].pos = i;
            stack[sp].tape = ins->tape;
            sp++;
        } else if (ins->op == ']') {
            if (sp == 0) {
                free(stack);
                fatal("不匹配的 ']'");
            }
            StackItem top = stack[--sp];
            if (top.tape != ins->tape) {
                free(stack);
                fatal("循环括号与磁带编号不匹配");
            }
            prog->jump[i] = top.pos;
            prog->jump[top.pos] = i;
        }
    }
    if (sp != 0) {
        free(stack);
        fatal("不匹配的 '['");
    }
    free(stack);
}

/* ---------- 磁带操作 ---------- */
static void tape_one_init(TapeOne *t) {
    t->cap = INITIAL_TAPE_CAP;
    t->cells = (uint32_t *)xcalloc(t->cap, sizeof(uint32_t));
    t->ptr = 0;
    t->min_used = 0;
    t->max_used = 0;
}

static void tape_one_free(TapeOne *t) {
    free(t->cells);
    memset(t, 0, sizeof(*t));
}

static void tape_one_reset(TapeOne *t) {
    memset(t->cells, 0, t->cap * sizeof(uint32_t));
    t->ptr = 0;
    t->min_used = 0;
    t->max_used = 0;
}

static void tape_one_ensure(TapeOne *t, size_t idx) {
    if (idx >= t->cap) {
        size_t new_cap = idx + 1024;
        uint32_t *nb = (uint32_t *)realloc(t->cells, new_cap * sizeof(uint32_t));
        if (!nb) fatal("out of memory");
        memset(nb + t->cap, 0, (new_cap - t->cap) * sizeof(uint32_t));
        t->cells = nb;
        t->cap = new_cap;
    }
}

static uint32_t tape_one_get(TapeOne *t, size_t idx) {
    tape_one_ensure(t, idx);
    return t->cells[idx];
}

static void tape_one_set(TapeOne *t, size_t idx, uint32_t val) {
    tape_one_ensure(t, idx);
    t->cells[idx] = val;
    if (idx < t->min_used) t->min_used = idx;
    if (idx > t->max_used) t->max_used = idx;
}

static void tape_one_add(TapeOne *t, size_t idx, int delta) {
    tape_one_ensure(t, idx);
    uint32_t *c = &t->cells[idx];
    if (delta > 0) *c += (uint32_t)delta;
    else           *c -= (uint32_t)(-delta);  /* 无符号环绕 */
    if (idx < t->min_used) t->min_used = idx;
    if (idx > t->max_used) t->max_used = idx;
}

/* ---------- 程序 / 虚拟机管理 ---------- */
static void program_free(Program *p) {
    free(p->code);
    free(p->jump);
    free(p->heat);
    memset(p, 0, sizeof(*p));
}

static void tapes_init(Tapes *t) {
    for (int i = 0; i < 3; ++i) tape_one_init(&t->tapes[i]);
}

static void tapes_free(Tapes *t) {
    for (int i = 0; i < 3; ++i) tape_one_free(&t->tapes[i]);
}

static void tapes_reset(Tapes *t) {
    for (int i = 0; i < 3; ++i) tape_one_reset(&t->tapes[i]);
}

/* ---------- 输出缓冲 ---------- */
static void output_init(OutputBuffer *o) {
    memset(o, 0, sizeof(*o));
}

static void output_reset(OutputBuffer *o) {
    o->len = 0;
    o->truncated = 0;
    if (o->buf) o->buf[0] = '\0';
}

static void output_free(OutputBuffer *o) {
    free(o->buf);
    memset(o, 0, sizeof(*o));
}

static void output_append(OutputBuffer *o, char c) {
    if (o->cap == 0) {
        o->cap = 1024;
        o->buf = (char *)xmalloc(o->cap);
        o->len = 0;
        o->truncated = 0;
        o->buf[0] = '\0';
    }
    if (o->len + 2 >= o->cap) {
        size_t new_cap = o->cap * 2;
        char *nb = (char *)realloc(o->buf, new_cap);
        if (!nb) fatal("out of memory");
        o->buf = nb;
        o->cap = new_cap;
    }
    if (o->len >= OUTPUT_MAX_BYTES) {
        size_t trim = OUTPUT_MAX_BYTES / 4;
        if (trim < 1) trim = 1;
        if (trim > o->len) trim = o->len / 2;
        if (trim < 1) trim = 1;
        memmove(o->buf, o->buf + trim, o->len - trim);
        o->len -= trim;
        o->buf[o->len] = '\0';
        o->truncated = 1;
    }
    o->buf[o->len++] = c;
    o->buf[o->len] = '\0';
}

/* ---------- 输入 ---------- */
static int bf_input(VM *vm) {
    if (vm->input_mode && vm->input_pos < vm->input_len) {
        return (unsigned char)vm->input_buf[vm->input_pos++];
    }
    return 0; /* EOF 返回 0 */
}

/* ---------- 虚拟机重置 ---------- */
static void vm_reset_runtime(VM *vm) {
    memset(vm->prog.heat, 0, sizeof(uint64_t) * vm->prog.len);
    tapes_reset(&vm->tapes);
    output_reset(&vm->out);
    vm->ip = 0;
    vm->steps = 0;
    vm->paused = 1;
    vm->quit = 0;
    vm->finished = 0;
    vm->error = 0;
    vm->error_msg[0] = '\0';
    vm->input_pos = 0;
    vm->browse_focus = 0;
    vm->code_scroll = 0;
    vm->mem_scroll = 0;
    vm->display_tape = 0;
}

static void vm_free(VM *vm) {
    program_free(&vm->prog);
    tapes_free(&vm->tapes);
    output_free(&vm->out);
    free(vm->input_buf);
    memset(vm, 0, sizeof(*vm));
}

/* ---------- 执行单条指令 ---------- */
static void execute_one(VM *vm) {
    if (vm->error || vm->finished || vm->ip >= vm->prog.len) {
        if (!vm->error) vm->finished = 1;
        return;
    }

    Instr *ins = &vm->prog.code[vm->ip];
    vm->prog.heat[vm->ip]++;

    int t_idx = ins->tape - 1;  /* 0..2 */
    TapeOne *t = &vm->tapes.tapes[t_idx];

    switch (ins->op) {
    case '>':
        t->ptr++;
        tape_one_ensure(t, t->ptr);
        if (t->ptr > t->max_used) t->max_used = t->ptr;
        break;
    case '<':
        if (t->ptr == 0) {
            vm->error = 1;
            snprintf(vm->error_msg, sizeof(vm->error_msg),
                     "磁带 %d 指针下溢 (ptr=0)", ins->tape);
            vm->paused = 1;
            return;
        }
        t->ptr--;
        if (t->ptr < t->min_used) t->min_used = t->ptr;
        break;
    case '+':
        tape_one_add(t, t->ptr, 1);
        break;
    case '-':
        tape_one_add(t, t->ptr, -1);
        break;
    case '.':
        output_append(&vm->out, (char)(tape_one_get(t, t->ptr) & 0xFF));
        break;
    case ',':
        tape_one_set(t, t->ptr, (uint32_t)(bf_input(vm) & 0xFF));
        break;
    case '[':
        if (tape_one_get(t, t->ptr) == 0)
            vm->ip = vm->prog.jump[vm->ip];
        break;
    case ']':
        if (tape_one_get(t, t->ptr) != 0)
            vm->ip = vm->prog.jump[vm->ip];
        break;
    default:
        break;
    }

    vm->steps++;
    vm->ip++;
    if (vm->ip >= vm->prog.len) vm->finished = 1;
}

/* ---------- 热度分桶 (不变) ---------- */
static int heat_bucket(uint64_t n) {
    if (n == 0) return 0;
    if (n < 2) return 1;
    if (n < 8) return 2;
    if (n < 32) return 3;
    if (n < 128) return 4;
    if (n < 512) return 5;
    if (n < 2048) return 6;
    return 7;
}

/* ---------- 颜色 ---------- */
static void init_colors(void) {
    if (!has_colors()) return;
    start_color();
    use_default_colors();
    init_pair(1, COLOR_WHITE, -1);
    init_pair(2, COLOR_CYAN, -1);
    init_pair(3, COLOR_GREEN, -1);
    init_pair(4, COLOR_YELLOW, -1);
    init_pair(5, COLOR_MAGENTA, -1);
    init_pair(6, COLOR_RED, -1);
    init_pair(7, COLOR_RED, -1);
}

/* ---------- 简单绘制辅助 ---------- */
static void draw_hline(int y, int x, int w) {
    if (w > 0) mvhline(y, x, ACS_HLINE, w);
}

static void draw_title(int y, int x, int w, const char *title) {
    if (w <= 0) return;
    mvprintw(y, x, "%s", title);
    int len = (int)strlen(title);
    if (len + 1 < w) mvhline(y, x + len + 1, ACS_HLINE, w - len - 1);
}

static long long clamp_ll(long long v, long long lo, long long hi) {
    if (v < lo) return lo;
    if (v > hi) return hi;
    return v;
}

/* ---------- 界面绘制 ---------- */
static void render_header(const VM *vm, int maxx) {
    attron(A_BOLD);
    /* 显示三条磁带的指针和当前值 */
    char info[256];
    char tape_info[3][64];
    for (int i = 0; i < 3; ++i) {
        const TapeOne *t = &vm->tapes.tapes[i];
        snprintf(tape_info[i], sizeof(tape_info[i]),
                 "T%d:%zu.%u", i+1, t->ptr, tape_one_get((TapeOne *)&vm->tapes.tapes[i], t->ptr));
    }
    snprintf(info, sizeof(info),
             "BF3 | steps=%" PRIu64 " | ip=%zu/%zu | %s %s %s | speed=%u/s | %s | focus=%s",
             vm->steps, vm->ip, vm->prog.len,
             tape_info[0], tape_info[1], tape_info[2],
             vm->steps_per_frame,
             vm->paused ? "PAUSED" : "RUNNING",
             vm->browse_focus == 0 ? "SOURCE" : "MEMORY");
    mvprintw(0, 0, "%s", info);
    attroff(A_BOLD);
    draw_hline(1, 0, maxx);
}

static void render_source_pane(VM *vm, int y, int h, int w) {
    if (h <= 1 || w <= 8) return;
    draw_title(y, 0, w, "Source heatmap");

    int inner_h = h - 1;
    int insts_per_row = (w - 8) / 2;   /* 每条指令占2个字符 */
    if (insts_per_row < 1) insts_per_row = 1;

    long long total_rows = (long long)(vm->prog.len + insts_per_row - 1) / insts_per_row;
    if (total_rows < 1) total_rows = 1;

    if (vm->paused) {
        vm->code_scroll = clamp_ll(vm->code_scroll, 0, total_rows - 1);
    } else {
        long long ip_row = (long long)vm->ip / insts_per_row;
        vm->code_scroll = clamp_ll(ip_row - inner_h / 2, 0, total_rows - 1);
    }

    long long start_row = vm->code_scroll;
    for (int row = 0; row < inner_h; ++row) {
        long long row_idx = start_row + row;
        size_t start_inst = (size_t)row_idx * (size_t)insts_per_row;
        if (start_inst >= vm->prog.len) break;

        mvprintw(y + 1 + row, 0, "%06zu ", start_inst);
        for (int col = 0; col < insts_per_row; ++col) {
            size_t idx = start_inst + (size_t)col;
            if (idx >= vm->prog.len) break;
            Instr *ins = &vm->prog.code[idx];
            char buf[3] = { ins->op, (char)('0' + ins->tape), '\0' };
            int pair = heat_bucket(vm->prog.heat[idx]);
            if (has_colors()) attron(COLOR_PAIR(pair));
            if (idx == vm->ip) attron(A_REVERSE | A_BOLD);
            mvprintw(y + 1 + row, 7 + col * 2, "%s", buf);
            if (idx == vm->ip) attroff(A_REVERSE | A_BOLD);
            if (has_colors()) attroff(COLOR_PAIR(pair));
        }
    }

    mvprintw(y + h - 1, 0, "Rows %lld..%lld / total %lld rows",
             start_row,
             clamp_ll(start_row + inner_h - 1, 0, total_rows - 1),
             total_rows);
}

static void render_memory_normal(VM *vm, int y, int h, int w) {
    if (h <= 1 || w <= 8) return;
    int tape_idx = vm->display_tape;
    const TapeOne *t = &vm->tapes.tapes[tape_idx];

    char title[64];
    snprintf(title, sizeof(title), "Memory Tape %d", tape_idx + 1);
    draw_title(y, 0, w, title);

    int inner_h = h - 1;
    /* 每个单元十进制最大10位，十六进制8位，加空格。分配12字符宽度 */
    int cell_width = 12;
    int cells_per_row = (w - 8) / cell_width;
    if (cells_per_row < 1) cells_per_row = 1;

    size_t min = t->min_used;
    size_t max = t->max_used;
    if (max < min) max = min;
    size_t ptr = t->ptr;
    long long visible = (long long)inner_h * cells_per_row;

    long long min_scroll = (long long)min;
    long long max_scroll = (long long)max;
    if ((long long)(max - min + 1) > visible)
        max_scroll = (long long)max - visible + cells_per_row;
    if (max_scroll < min_scroll) max_scroll = min_scroll;

    if (vm->paused) {
        vm->mem_scroll = clamp_ll(vm->mem_scroll, min_scroll, max_scroll);
    } else {
        vm->mem_scroll = clamp_ll((long long)ptr - visible / 2, min_scroll, max_scroll);
    }

    long long start = vm->mem_scroll;
    for (int row = 0; row < inner_h; ++row) {
        long long base = start + (long long)row * cells_per_row;
        mvprintw(y + 1 + row, 0, "%06lld ", base);
        for (int col = 0; col < cells_per_row; ++col) {
            long long idx = base + col;
            if (idx < (long long)min || idx > (long long)max) {
                if (vm->pad_zero) {
                    if (idx == (long long)ptr) attron(A_REVERSE | A_BOLD);
                    if (vm->hex_mode) mvprintw(y + 1 + row, 7 + col * cell_width, "%08X ", 0u);
                    else mvprintw(y + 1 + row, 7 + col * cell_width, "%10u ", 0u);
                    if (idx == (long long)ptr) attroff(A_REVERSE | A_BOLD);
                } else {
                    /* 留空 */
                }
                continue;
            }
            uint32_t v = tape_one_get((TapeOne *)&vm->tapes.tapes[tape_idx], (size_t)idx);
            if ((size_t)idx == ptr) attron(A_REVERSE | A_BOLD);
            if (vm->hex_mode)
                mvprintw(y + 1 + row, 7 + col * cell_width, vm->pad_zero ? "%08X " : "%8X ", v);
            else
                mvprintw(y + 1 + row, 7 + col * cell_width, vm->pad_zero ? "%10u " : "%10u ", v);
            if ((size_t)idx == ptr) attroff(A_REVERSE | A_BOLD);
        }
    }

    mvprintw(y + h - 1, 0, "Tape %d range [%zu..%zu] used=%zu cells | scroll=%lld",
             tape_idx + 1, min, max,
             (max >= min) ? (max - min + 1) : 0,
             start);
}

static void render_output_pane(const VM *vm, int y, int h, int w) {
    if (h <= 1 || w <= 1) return;
    draw_title(y, 0, w, "Program output");

    int inner_h = h - 1;
    if (inner_h <= 0) return;

    size_t visible = (size_t)inner_h * (size_t)(w - 1);
    size_t start = 0;
    if (vm->out.len > visible) start = vm->out.len - visible;

    int row = 0, col = 0;
    for (size_t i = start; i < vm->out.len && row < inner_h; ++i) {
        unsigned char c = (unsigned char)vm->out.buf[i];
        if (c == '\n') { row++; col = 0; continue; }
        mvaddch(y + 1 + row, col, isprint(c) ? c : '.');
        col++;
        if (col >= w - 1) { row++; col = 0; }
    }
    if (vm->out.truncated)
        mvprintw(y + h - 1, 0, "[output truncated, showing latest bytes]");
}

static void render_status(const VM *vm, int maxy, int maxx) {
    int y = maxy - 2;
    if (y < 2) y = 2;
    draw_hline(y, 0, maxx);

    uint64_t hottest = 0;
    size_t hottest_ip = 0;
    for (size_t i = 0; i < vm->prog.len; ++i) {
        if (vm->prog.heat[i] > hottest) {
            hottest = vm->prog.heat[i];
            hottest_ip = i;
        }
    }

    char hotstr[8] = "?";
    if (vm->prog.len > 0) {
        Instr *ins = &vm->prog.code[hottest_ip];
        snprintf(hotstr, sizeof(hotstr), "%c%d", ins->op, ins->tape);
    }

    mvprintw(y + 1, 0,
             "hot ip=%zu (%s) count=%" PRIu64 " | output=%zu bytes | hex=%s pad0=%s | tape=%d | %s",
             hottest_ip, hotstr, hottest, vm->out.len,
             vm->hex_mode ? "on" : "off",
             vm->pad_zero ? "on" : "off",
             vm->display_tape + 1,
             vm->paused ? "PAUSED" : "RUNNING");

    if (vm->error) {
        attron(A_BOLD | COLOR_PAIR(6));
        mvprintw(y + 2, 0, "ERROR: %s", vm->error_msg);
        attroff(A_BOLD | COLOR_PAIR(6));
    }
}

static void render_help(const VM *vm, int maxy, int maxx) {
    if (!vm->show_help) return;
    int y = maxy - 1;
    if (y < 0) return;
    mvhline(y, 0, ACS_HLINE, maxx);
    mvprintw(y, 0,
             "Tab focus=%s | 1/2/3 switch tape | arrows/PgUp/PgDown/Home/End browse | q quit | space pause/resume | s step | x hex | z pad0 | +/- speed | r reset | h help",
             vm->browse_focus == 0 ? "SOURCE" : "MEMORY");
}

static void render_screen(VM *vm) {
    int maxy, maxx;
    getmaxyx(stdscr, maxy, maxx);
    erase();

    render_header(vm, maxx);

    int top = 2;
    int reserved_bottom = vm->error ? 3 : (vm->show_help ? 2 : 1);
    int output_h = 5;
    if (maxy - top - reserved_bottom < output_h + 8) output_h = 3;

    int content_bottom = maxy - reserved_bottom - output_h;
    if (content_bottom <= top) content_bottom = top + 1;
    int content_h = content_bottom - top;
    if (content_h < 4) content_h = 4;

    int source_h = (content_h * 55) / 100;
    if (source_h < 4) source_h = 4;
    if (source_h > content_h - 4) source_h = content_h - 4;
    int memory_h = content_h - source_h;
    if (memory_h < 4) {
        memory_h = 4;
        source_h = content_h - memory_h;
        if (source_h < 4) source_h = 4;
    }

    render_source_pane(vm, top, source_h, maxx);
    int mem_y = top + source_h;
    render_memory_normal(vm, mem_y, memory_h, maxx);
    render_output_pane(vm, top + source_h + memory_h, output_h, maxx);
    render_status(vm, maxy, maxx);
    render_help(vm, maxy, maxx);
    refresh();
}

/* ---------- 滚动处理 ---------- */
static void focus_scroll(VM *vm, int ch) {
    int maxy, maxx;
    getmaxyx(stdscr, maxy, maxx);
    int top = 2;
    int reserved_bottom = vm->error ? 3 : (vm->show_help ? 2 : 1);
    int output_h = 5;
    if (maxy - top - reserved_bottom < output_h + 8) output_h = 3;
    int content_bottom = maxy - reserved_bottom - output_h;
    if (content_bottom <= top) content_bottom = top + 1;
    int content_h = content_bottom - top;
    int source_h = (content_h * 55) / 100;
    if (source_h < 4) source_h = 4;
    if (source_h > content_h - 4) source_h = content_h - 4;
    int memory_h = content_h - source_h;
    if (memory_h < 4) memory_h = 4;

    if (vm->browse_focus == 0) { /* 源代码 */
        int insts_per_row = (maxx - 8) / 2;
        if (insts_per_row < 1) insts_per_row = 1;
        long long total_rows = (long long)(vm->prog.len + insts_per_row - 1) / insts_per_row;
        if (total_rows < 1) total_rows = 1;

        switch (ch) {
            case KEY_UP: vm->code_scroll--; break;
            case KEY_DOWN: vm->code_scroll++; break;
            case KEY_PPAGE: vm->code_scroll -= (source_h - 2); break;
            case KEY_NPAGE: vm->code_scroll += (source_h - 2); break;
            case KEY_HOME: vm->code_scroll = 0; break;
            case KEY_END: vm->code_scroll = total_rows - 1; break;
        }
        vm->code_scroll = clamp_ll(vm->code_scroll, 0, total_rows - 1);
    } else { /* 内存 */
        int cell_width = 12;
        int cells_per_row = (maxx - 8) / cell_width;
        if (cells_per_row < 1) cells_per_row = 1;
        long long rows = memory_h - 1;
        if (rows < 1) rows = 1;

        const TapeOne *t = &vm->tapes.tapes[vm->display_tape];
        long long min = (long long)t->min_used;
        long long max = (long long)t->max_used;
        if (max < min) max = min;

        long long visible = rows * cells_per_row;
        long long min_scroll = min;
        long long max_scroll = max;
        if ((max - min + 1) > visible) max_scroll = max - visible + cells_per_row;
        if (max_scroll < min_scroll) max_scroll = min_scroll;

        switch (ch) {
            case KEY_UP: vm->mem_scroll -= cells_per_row; break;
            case KEY_DOWN: vm->mem_scroll += cells_per_row; break;
            case KEY_PPAGE: vm->mem_scroll -= cells_per_row * (memory_h - 2); break;
            case KEY_NPAGE: vm->mem_scroll += cells_per_row * (memory_h - 2); break;
            case KEY_HOME: vm->mem_scroll = min_scroll; break;
            case KEY_END: vm->mem_scroll = max_scroll; break;
        }
        vm->mem_scroll = clamp_ll(vm->mem_scroll, min_scroll, max_scroll);
    }
}

/* ---------- 键盘处理 ---------- */
static void handle_key(VM *vm, int ch) {
    switch (ch) {
        case 'q': case 'Q': vm->quit = 1; break;
        case ' ': vm->paused = !vm->paused; break;
        case 's': case 'S':
            if (vm->paused && !vm->finished && !vm->error) execute_one(vm);
            break;
        case 'x': case 'X': vm->hex_mode = !vm->hex_mode; break;
        case 'z': case 'Z': vm->pad_zero = !vm->pad_zero; break;
        case '+': case '=':
            if (vm->steps_per_frame < MAX_STEPS_PER_FRAME / 2) vm->steps_per_frame *= 2;
            else vm->steps_per_frame = MAX_STEPS_PER_FRAME;
            break;
        case '-': case '_':
            if (vm->steps_per_frame > MIN_STEPS_PER_FRAME) vm->steps_per_frame /= 2;
            if (vm->steps_per_frame < MIN_STEPS_PER_FRAME) vm->steps_per_frame = MIN_STEPS_PER_FRAME;
            break;
        case 'r': case 'R':
            vm_reset_runtime(vm);
            break;
        case 'h': case 'H':
            vm->show_help = !vm->show_help;
            break;
        case '\t':
            if (vm->paused) vm->browse_focus = 1 - vm->browse_focus;
            break;
        case '1': vm->display_tape = 0; break;
        case '2': vm->display_tape = 1; break;
        case '3': vm->display_tape = 2; break;
        case KEY_UP: case KEY_DOWN:
        case KEY_PPAGE: case KEY_NPAGE:
        case KEY_HOME: case KEY_END:
            if (vm->paused) focus_scroll(vm, ch);
            break;
        default: break;
    }
}

/* ---------- 主循环 ---------- */
static void run_vm(VM *vm) {
    nodelay(stdscr, TRUE);
    keypad(stdscr, TRUE);
    curs_set(0);
    init_colors();

    const int frame_ms = 16;
    uint64_t last_frame = 0;  /* 将在循环中初始化 */

    while (!vm->quit) {
        int ch;
        while ((ch = getch()) != ERR) {
            handle_key(vm, ch);
            if (vm->quit) break;
        }
        if (vm->quit) break;

        if (!vm->paused && !vm->finished && !vm->error) {
            for (unsigned i = 0; i < vm->steps_per_frame && !vm->quit && !vm->finished && !vm->paused && !vm->error; ++i) {
                execute_one(vm);
            }
        }

        render_screen(vm);
        if (vm->finished) {
            mvprintw(LINES - 1, 0, "Program finished. Press q to quit or r to run again.");
            refresh();
        } else if (vm->error) {
            mvprintw(LINES - 1, 0, "Runtime error. Press r to reset or q to quit.");
            refresh();
        }

        uint64_t now = 0;
        struct timespec ts;
        clock_gettime(CLOCK_MONOTONIC, &ts);
        now = (uint64_t)ts.tv_sec * 1000000000ull + (uint64_t)ts.tv_nsec;
        if (last_frame == 0) last_frame = now;
        uint64_t elapsed = now - last_frame;
        uint64_t target = (uint64_t)frame_ms * 1000000ull;
        if (elapsed < target) napms((int)((target - elapsed) / 1000000ull));
        last_frame = now;
    }
}

/* ---------- 入口 ---------- */
int main(int argc, char **argv) {
    if (argc < 2) {
        fprintf(stderr,
                "Usage: %s program.bf [input.txt]\n\n"
                "Keys:\n"
                "  q quit | space pause/resume | s step | x hex | z pad0 | +/- speed | r reset | h help\n"
                "  Tab focus | 1/2/3 switch tape | arrows/PgUp/PgDown/Home/End browse\n",
                argv[0]);
        return 1;
    }

    const char *program_path = argv[1];
    const char *input_path = (argc >= 3) ? argv[2] : NULL;

    size_t src_len = 0;
    char *src = read_file_all(program_path, &src_len);

    VM vm;
    memset(&vm, 0, sizeof(vm));
    output_init(&vm.out);
    parse_3tape_program(src, src_len, &vm.prog);
    tapes_init(&vm.tapes);

    vm.steps_per_frame = DEFAULT_STEPS_PER_FRAME;
    vm.show_help = 1;
    vm.paused = 1;
    vm.browse_focus = 0;
    vm.code_scroll = 0;
    vm.mem_scroll = 0;
    vm.hex_mode = 0;
    vm.pad_zero = 1;
    vm.display_tape = 0;

    if (input_path) {
        vm.input_buf = read_file_all(input_path, &vm.input_len);
        vm.input_mode = 1;
    }

    free(src);

    initscr();
    noecho();
    cbreak();
    keypad(stdscr, TRUE);
    nodelay(stdscr, TRUE);
    curs_set(0);
    if (has_colors()) init_colors();

    run_vm(&vm);

    endwin();
    vm_free(&vm);
    return 0;
}