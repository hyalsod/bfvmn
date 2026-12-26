/*
 * Minimal libgcc replacement for soft-float rv32ima userland.
 *
 * The musl.cc toolchain only ships ilp32d (hard-float) libgcc, which cannot
 * be linked into an ilp32 (soft-float) static PIE.  This file supplies the
 * integer helpers that userland actually uses plus no-op stubs for the
 * 128-bit long double helpers referenced by musl's printf machinery.
 * The long double paths are never executed by the minimal shell/init tools.
 */
typedef long double tf3;

typedef union {
    unsigned long long u[2];
    tf3 f;
} tf3_union;

static tf3 zero_tf3(void)
{
    tf3_union z;
    z.u[0] = 0;
    z.u[1] = 0;
    return z.f;
}

tf3 __addtf3(tf3 a, tf3 b) { (void)b; return a; }
tf3 __subtf3(tf3 a, tf3 b) { (void)b; return a; }
tf3 __multf3(tf3 a, tf3 b) { (void)b; return a; }
tf3 __divtf3(tf3 a, tf3 b) { (void)b; return a; }
tf3 __negtf2(tf3 a) { return a; }
tf3 __extenddftf2(double a) { (void)a; return zero_tf3(); }
tf3 __extendsftf2(float a) { (void)a; return zero_tf3(); }
double __trunctfdf2(tf3 a) { (void)a; return 0.0; }
float __trunctfsf2(tf3 a) { (void)a; return 0.0f; }
int __fixtfsi(tf3 a) { (void)a; return 0; }
unsigned int __fixunstfsi(tf3 a) { (void)a; return 0; }
tf3 __floatsitf(int a) { (void)a; return zero_tf3(); }
tf3 __floatunsitf(unsigned int a) { (void)a; return zero_tf3(); }
int __eqtf2(tf3 a, tf3 b) { (void)a; (void)b; return 0; }
int __netf2(tf3 a, tf3 b) { (void)a; (void)b; return 0; }
int __lttf2(tf3 a, tf3 b) { (void)a; (void)b; return 0; }
int __letf2(tf3 a, tf3 b) { (void)a; (void)b; return 0; }
int __gttf2(tf3 a, tf3 b) { (void)a; (void)b; return 0; }
int __getf2(tf3 a, tf3 b) { (void)a; (void)b; return 0; }
int __cmptf2(tf3 a, tf3 b) { (void)a; (void)b; return 0; }
int __unordtf2(tf3 a, tf3 b) { (void)a; (void)b; return 0; }

/* Single/double soft-float stubs: referenced by musl printf/strtod code,
 * never executed by the minimal shell applets. */
float __addsf3(float a, float b) { (void)b; return a; }
float __subsf3(float a, float b) { (void)b; return a; }
float __mulsf3(float a, float b) { (void)b; return a; }
float __divsf3(float a, float b) { (void)b; return a; }
float __negsf2(float a) { return a; }
float __floatsisf(int a) { (void)a; return 0.0f; }
float __floatunsisf(unsigned int a) { (void)a; return 0.0f; }
int __fixsfsi(float a) { (void)a; return 0; }
unsigned int __fixunssfsi(float a) { (void)a; return 0; }
int __eqsf2(float a, float b) { (void)a; (void)b; return 0; }
int __nesf2(float a, float b) { (void)a; (void)b; return 0; }
int __ltsf2(float a, float b) { (void)a; (void)b; return 0; }
int __lesf2(float a, float b) { (void)a; (void)b; return 0; }
int __gtsf2(float a, float b) { (void)a; (void)b; return 0; }
int __gesf2(float a, float b) { (void)a; (void)b; return 0; }
int __cmpsf2(float a, float b) { (void)a; (void)b; return 0; }
int __unordsf2(float a, float b) { (void)a; (void)b; return 0; }

double __adddf3(double a, double b) { (void)b; return a; }
double __subdf3(double a, double b) { (void)b; return a; }
double __muldf3(double a, double b) { (void)b; return a; }
double __divdf3(double a, double b) { (void)b; return a; }
double __negdf2(double a) { return a; }
double __floatsidf(int a) { (void)a; return 0.0; }
double __floatunsidf(unsigned int a) { (void)a; return 0.0; }
int __fixdfsi(double a) { (void)a; return 0; }
unsigned int __fixunsdfsi(double a) { (void)a; return 0; }
float __truncdfsf2(double a) { (void)a; return 0.0f; }
int __eqdf2(double a, double b) { (void)a; (void)b; return 0; }
int __nedf2(double a, double b) { (void)a; (void)b; return 0; }
int __ltdf2(double a, double b) { (void)a; (void)b; return 0; }
int __ledf2(double a, double b) { (void)a; (void)b; return 0; }
int __gtdf2(double a, double b) { (void)a; (void)b; return 0; }
int __gedf2(double a, double b) { (void)a; (void)b; return 0; }
int __cmpdf2(double a, double b) { (void)a; (void)b; return 0; }
int __unorddf2(double a, double b) { (void)a; (void)b; return 0; }

unsigned long long __udivdi3(unsigned long long n, unsigned long long d)
{
    unsigned long long q = 0, r = 0;
    int i;
    if (d == 0)
        return 0;
    for (i = 63; i >= 0; i--) {
        unsigned long long bit = (n >> i) & 1ULL;
        int carry = (int)(r >> 63);
        r = (r << 1) | bit;
        if (carry || r >= d) {
            r -= d;
            q |= 1ULL << i;
        }
    }
    return q;
}

unsigned long long __umoddi3(unsigned long long n, unsigned long long d)
{
    unsigned long long r = 0;
    int i;
    if (d == 0)
        return 0;
    for (i = 63; i >= 0; i--) {
        unsigned long long bit = (n >> i) & 1ULL;
        int carry = (int)(r >> 63);
        r = (r << 1) | bit;
        if (carry || r >= d)
            r -= d;
    }
    return r;
}

long long __divdi3(long long a, long long b)
{
    unsigned long long ua, ub, uq;
    int neg = 0;
    if (a < 0) { ua = -(unsigned long long)a; neg ^= 1; } else ua = (unsigned long long)a;
    if (b < 0) { ub = -(unsigned long long)b; neg ^= 1; } else ub = (unsigned long long)b;
    uq = __udivdi3(ua, ub);
    return neg ? -(long long)uq : (long long)uq;
}

long long __moddi3(long long a, long long b)
{
    unsigned long long ua, ub, ur;
    int neg = 0;
    if (a < 0) { ua = -(unsigned long long)a; neg = 1; } else ua = (unsigned long long)a;
    if (b < 0) { ub = -(unsigned long long)b; } else ub = (unsigned long long)b;
    ur = __umoddi3(ua, ub);
    return neg ? -(long long)ur : (long long)ur;
}

unsigned long long __muldi3(unsigned long long a, unsigned long long b)
{
    unsigned int al = (unsigned int)a;
    unsigned int ah = (unsigned int)(a >> 32);
    unsigned int bl = (unsigned int)b;
    unsigned int bh = (unsigned int)(b >> 32);
    unsigned long long ll = (unsigned long long)al * bl;
    unsigned int mid = (unsigned int)(ll >> 32) + al * bh + ah * bl;
    return (ll & 0xffffffffULL) | ((unsigned long long)mid << 32);
}

unsigned long long __ashldi3(unsigned long long a, int b)
{
    unsigned int lo = (unsigned int)a;
    unsigned int hi = (unsigned int)(a >> 32);
    if (b == 0)
        return a;
    if (b >= 64)
        return 0;
    if (b >= 32) {
        hi = lo << (b - 32);
        lo = 0;
    } else {
        hi = (hi << b) | (lo >> (32 - b));
        lo <<= b;
    }
    return ((unsigned long long)hi << 32) | lo;
}

unsigned long long __lshrdi3(unsigned long long a, int b)
{
    unsigned int lo = (unsigned int)a;
    unsigned int hi = (unsigned int)(a >> 32);
    if (b == 0)
        return a;
    if (b >= 64)
        return 0;
    if (b >= 32) {
        lo = hi >> (b - 32);
        hi = 0;
    } else {
        lo = (lo >> b) | (hi << (32 - b));
        hi >>= b;
    }
    return ((unsigned long long)hi << 32) | lo;
}

long long __ashrdi3(long long a, int b)
{
    unsigned int lo = (unsigned int)a;
    int hi = (int)((unsigned long long)a >> 32);
    if (b == 0)
        return a;
    if (b >= 64)
        return hi < 0 ? -1LL : 0LL;
    if (b >= 32) {
        lo = (unsigned int)(hi >> (b - 32));
        hi = hi >> 31;
    } else {
        lo = (lo >> b) | ((unsigned int)hi << (32 - b));
        hi = hi >> b;
    }
    return ((long long)hi << 32) | lo;
}

int __clzsi2(unsigned int x)
{
    int n = 0;
    if (x == 0)
        return 32;
    if ((x & 0xffff0000U) == 0) { n += 16; x <<= 16; }
    if ((x & 0xff000000U) == 0) { n += 8; x <<= 8; }
    if ((x & 0xf0000000U) == 0) { n += 4; x <<= 4; }
    if ((x & 0xc0000000U) == 0) { n += 2; x <<= 2; }
    if ((x & 0x80000000U) == 0) { n += 1; }
    return n;
}

int __ctzsi2(unsigned int x)
{
    int n = 0;
    if (x == 0)
        return 32;
    if ((x & 0x0000ffffU) == 0) { n += 16; x >>= 16; }
    if ((x & 0x000000ffU) == 0) { n += 8; x >>= 8; }
    if ((x & 0x0000000fU) == 0) { n += 4; x >>= 4; }
    if ((x & 0x00000003U) == 0) { n += 2; x >>= 2; }
    if ((x & 0x00000001U) == 0) { n += 1; }
    return n;
}

int __popcountsi2(unsigned int x)
{
    int n = 0;
    while (x) { x &= x - 1; n++; }
    return n;
}

unsigned int __bswapsi2(unsigned int x)
{
    return ((x & 0x000000ffU) << 24) | ((x & 0x0000ff00U) << 8) |
           ((x & 0x00ff0000U) >> 8) | ((x & 0xff000000U) >> 24);
}

unsigned long long __bswapdi2(unsigned long long x)
{
    unsigned int lo = __bswapsi2((unsigned int)x);
    unsigned int hi = __bswapsi2((unsigned int)(x >> 32));
    return ((unsigned long long)lo << 32) | hi;
}
