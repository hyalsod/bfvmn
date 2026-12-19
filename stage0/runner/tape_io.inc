/* Tape allocation and buffered host I/O. */


/* ==========================================================================
 * 6. 磁带（双向可增长、零初始化）
 * ========================================================================== */

typedef struct {
    unsigned char *mem; /* 分配区 */
    size_t cap;         /* 分配字节数（= hi - lo） */
    int64_t lo;         /* mem[0] 对应的地址 */
    int64_t hi;         /* mem[cap-1] 对应地址 + 1 */
    size_t max_cap;     /* 跨度上限（0 = 不限制） */
} Tape;

/*
 * 确保地址 addr 可访问，必要时重新分配。
 *
 * 增长策略：容量按 2 倍几何增长（且保证 >= 当前跨度的 2 倍），
 * 所以「一路向右」的程序也只需要 O(log n) 次 realloc。
 * 旧数据**只拷贝真正被触及过的区间 [amin, amax]** —— 区间外一定是 0，
 * 而新缓冲区来自 calloc，本来就是 0。
 *
 * max_cap 是跨度上限：need > max_cap 时直接报错（不静默截断）。
 * 返回 0 成功，-1 失败（已打印错误信息）。
 */
static int tape_ensure(Tape *t, int64_t addr, int64_t amin, int64_t amax)
{
    int64_t need_lo = (t->cap != 0) ? t->lo : 0;
    int64_t need_hi = (t->cap != 0) ? t->hi : 0;
    int64_t span = (t->cap != 0) ? (t->hi - t->lo) : 0;
    int64_t need;
    int64_t newcap;
    int64_t new_lo;
    unsigned char *nm;

    if (addr < need_lo) {
        need_lo = addr;
    }
    if (addr >= need_hi) {
        need_hi = addr + 1;
    }
    need = need_hi - need_lo;

    if (t->cap == 0) {
        newcap = 1 << 16; /* 初始 64 KiB */
    } else {
        newcap = (int64_t)((t->cap > (size_t)INT64_MAX) ? INT64_MAX : t->cap);
        if (span <= INT64_MAX / 2 && newcap < span * 2) {
            newcap = span * 2;
        }
    }
    while (newcap < need) {
        if (newcap > INT64_MAX / 2) {
            newcap = need;
            break;
        }
        newcap *= 2;
    }
    if (t->max_cap != 0) {
        if (need > (int64_t)t->max_cap) {
            fprintf(stderr,
                    "[bf_run] error: tape needs %lld bytes of span but --max-tape is %llu\n",
                    (long long)need, (unsigned long long)t->max_cap);
            return -1;
        }
        if (newcap > (int64_t)t->max_cap) {
            newcap = (int64_t)t->max_cap;
        }
    }
    if (newcap < need || newcap <= 0) {
        fprintf(stderr, "[bf_run] error: tape span %lld bytes is not allocatable\n",
                (long long)need);
        return -1;
    }
    if ((uint64_t)newcap > (uint64_t)SIZE_MAX) {
        fprintf(stderr, "[bf_run] error: tape span %lld bytes overflows size_t\n",
                (long long)need);
        return -1;
    }

    /*
     * 新起点。
     *
     * 首次分配（span == 0）时**必须把地址 0 钉在缓冲区开头**，不能居中：
     * 居中会让「0 左边那半个缓冲区」变成永远用不上的空白，而它照样计入
     * --max-tape 的跨度上限。实测后果是 --max-tape 1000 配一个只用到地址
     * 999 的程序会误报失败（跨度算成 1499 > 1000）。BF 的磁带从 0 开始、
     * 绝大多数程序只向右走，把整个容量留给增长方向才是对的；真往左走时
     * 下面的几何增长会自然扩展左侧。
     *
     * 后续扩容才做居中：让旧数据两侧各有增长余量，减少 realloc 次数。
     */
    if (span == 0) {
        new_lo = need_lo;
    } else {
        new_lo = t->lo - (newcap - span) / 2;
    }
    if (new_lo > need_lo) {
        new_lo = need_lo;
    }
    if (new_lo < need_hi - newcap) {
        new_lo = need_hi - newcap;
    }

    nm = (unsigned char *)calloc((size_t)newcap, 1);
    if (nm == NULL) {
        fprintf(stderr, "[bf_run] error: out of memory (tape %lld bytes)\n",
                (long long)newcap);
        return -1;
    }
    if (t->mem != NULL) {
        /* 只搬「被触及」的区间，并夹到旧缓冲区的有效范围内 */
        int64_t c0 = amin;
        int64_t c1 = amax + 1;
        if (c0 < t->lo) {
            c0 = t->lo;
        }
        if (c1 > t->hi) {
            c1 = t->hi;
        }
        if (c1 > c0) {
            memcpy(nm + (size_t)(c0 - new_lo), t->mem + (size_t)(c0 - t->lo),
                   (size_t)(c1 - c0));
        }
        free(t->mem);
    }
    t->mem = nm;
    t->cap = (size_t)newcap;
    t->lo = new_lo;
    t->hi = new_lo + newcap;
    return 0;
}

/* ==========================================================================
 * 7. 带缓冲的输出 / 输入
 * ========================================================================== */

#define IO_BUF_SIZE (1u << 16) /* 64 KiB */

typedef struct {
    FILE *f;
    unsigned char *buf;
    size_t len;
    uint64_t total; /* 已写出的字节数（统计用） */
} OutBuf;

/* 把缓冲内容写出并 fflush；0 成功，-1 失败 */
static int ob_flush(OutBuf *o)
{
    if (o->len != 0) {
        size_t w = fwrite(o->buf, 1, o->len, o->f);
        if (w != o->len) {
            o->len = 0;
            return -1;
        }
        o->len = 0;
    }
    if (fflush(o->f) != 0) {
        return -1;
    }
    return 0;
}

/* Use stdio buffering directly: a full-buffer fread waits for more lines
 * on terminals and for EOF on pipes whose writer is still open. */
static int ib_getc(FILE *in)
{
    int c = fgetc(in);
    return c == EOF ? -1 : c;
}

#include "../linux_syscalls.h"

