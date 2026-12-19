/* Common diagnostics, allocation, timing and argument helpers. */

static void die(int code, const char *fmt, ...)
{
    va_list ap;
    fflush(stdout);
    fputs("[bf_run] error: ", stderr);
    va_start(ap, fmt);
    vfprintf(stderr, fmt, ap);
    va_end(ap);
    fputc('\n', stderr);
    fflush(stderr);
    exit(code);
}

/* 带检查的 malloc：失败即致命错误 */
static void *xmalloc(size_t n)
{
    void *p;
    if (n == 0) {
        n = 1; /* 保证返回非 NULL，调用方可以放心 free */
    }
    p = malloc(n);
    if (p == NULL) {
        die(1, "out of memory (malloc %llu bytes)", (unsigned long long)n);
    }
    return p;
}

/* 单调时钟，单位秒（用于墙钟计时；不是 CPU 时间） */
static double now_seconds(void)
{
#ifdef _WIN32
    static LARGE_INTEGER freq;
    static int freq_ok = 0;
    LARGE_INTEGER c;
    if (!freq_ok) {
        if (!QueryPerformanceFrequency(&freq) || freq.QuadPart == 0) {
            freq.QuadPart = 1;
        }
        freq_ok = 1;
    }
    QueryPerformanceCounter(&c);
    return (double)c.QuadPart / (double)freq.QuadPart;
#else
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        return (double)clock() / (double)CLOCKS_PER_SEC;
    }
    return (double)ts.tv_sec + (double)ts.tv_nsec * 1e-9;
#endif
}

/* 判断 argv 元素是不是选项（单独的 "-" 视为位置参数） */
static int is_option(const char *s)
{
    return s[0] == '-' && s[1] != '\0';
}

/* ==========================================================================
 * 1. 程序文件的整块载入（大文件用 mmap）
 * ========================================================================== */
