/* x86-64 native code generation for the fast execution path. */
#if defined(_M_X64) || defined(__x86_64__)
#define BF_JIT_X64 1
#ifdef _MSC_VER
#include <intrin.h>
#endif
typedef struct {
    unsigned char *data;
    size_t length;
} JitBuffer;

typedef struct {
    size_t displacement;
    size_t target;
} JitFixup;

typedef struct {
    unsigned char *mem;
    size_t off, cap;
    int64_t lo, min_addr, max_addr;
    uint64_t steps;
    int64_t lower;
} JitState;

typedef size_t (*JitEntryFn)(JitState *);

typedef struct {
    void *code;
    size_t code_size;
    JitEntryFn *entries;
} JitProgram;


static void jit_branch(JitBuffer *buffer, unsigned condition, size_t target,
                       JitFixup *fixups, size_t *fixup_count);
static void jit_jump(JitBuffer *buffer, size_t target, JitFixup *fixups,
                     size_t *fixup_count);
static void jit_byte(JitBuffer *buffer, unsigned value);
static void jit_u32(JitBuffer *buffer, uint32_t value);

static size_t jit_local_branch(JitBuffer *b, unsigned condition)
{
    jit_byte(b, 0x0F); jit_byte(b, condition);
    size_t at = b->length;
    jit_u32(b, 0);
    return at;
}

static size_t jit_local_jump(JitBuffer *b)
{
    jit_byte(b, 0xE9);
    size_t at = b->length;
    jit_u32(b, 0);
    return at;
}

static void jit_patch_local(JitBuffer *b, size_t at, size_t target)
{
    int32_t displacement = (int32_t)((int64_t)target - (int64_t)(at + 4));
    memcpy(b->data + at, &displacement, sizeof(displacement));
}

static void jit_byte(JitBuffer *buffer, unsigned value)
{
    buffer->data[buffer->length++] = (unsigned char)value;
}

static void jit_u32(JitBuffer *buffer, uint32_t value)
{
    memcpy(buffer->data + buffer->length, &value, sizeof(value));
    buffer->length += sizeof(value);
}

static void jit_u64(JitBuffer *buffer, uint64_t value)
{
    memcpy(buffer->data + buffer->length, &value, sizeof(value));
    buffer->length += sizeof(value);
}

static void jit_program_steps(JitBuffer *buffer, uint64_t count)
{
    if (count == 0) return;
    if (count <= INT32_MAX) {
        jit_byte(buffer, 0x49);
        jit_byte(buffer, 0x81);
        jit_byte(buffer, 0xC4);
        jit_u32(buffer, (uint32_t)count);
    } else {
        jit_byte(buffer, 0x48);
        jit_byte(buffer, 0xB8);
        jit_u64(buffer, count);
        jit_byte(buffer, 0x49);
        jit_byte(buffer, 0x01);
        jit_byte(buffer, 0xC4);
    }
}

static void jit_program_test_cell(JitBuffer *buffer)
{
    jit_byte(buffer, 0x43);
    jit_byte(buffer, 0x80);
    jit_byte(buffer, 0x3C);
    jit_byte(buffer, 0x11);
    jit_byte(buffer, 0x00);
}

/* Emit a byte access at mem[off + displacement]. r9 is mem and r10 is off. */
static void jit_cell_disp(JitBuffer *buffer, unsigned opcode, unsigned reg,
                          int32_t displacement)
{
    jit_byte(buffer, 0x43);
    jit_byte(buffer, opcode);
    jit_byte(buffer, 0x84 | (reg << 3));
    jit_byte(buffer, 0x11);
    jit_u32(buffer, (uint32_t)displacement);
}

/* A linear loop can be evaluated in one pass once its entire span has
 * already been visited. Otherwise resume in C to grow the tape or update
 * the visited range. The original operations remain available for that path. */
static void jit_linear_loop(JitBuffer *buffer, const Op *ip, size_t bailout,
                            JitFixup *fixups, size_t *fixup_count)
{
    /* rdx = lo + off; compare the two ends against the visited range. */
    jit_byte(buffer, 0x4B); jit_byte(buffer, 0x8D);
    jit_byte(buffer, 0x14); jit_byte(buffer, 0x2A);
    jit_byte(buffer, 0x48); jit_byte(buffer, 0x8D); jit_byte(buffer, 0x82);
    jit_u32(buffer, (uint32_t)-(int32_t)ip[1].aux);
    jit_byte(buffer, 0x4C); jit_byte(buffer, 0x39); jit_byte(buffer, 0xF0);
    jit_branch(buffer, 0x8C, bailout, fixups, fixup_count);
    jit_byte(buffer, 0x48); jit_byte(buffer, 0x8D); jit_byte(buffer, 0x82);
    jit_u32(buffer, ip[2].aux);
    jit_byte(buffer, 0x4C); jit_byte(buffer, 0x39); jit_byte(buffer, 0xF8);
    jit_branch(buffer, 0x8F, bailout, fixups, fixup_count);

    /* eax = number of iterations, using the precomputed modular inverse. */
    jit_byte(buffer, 0x43); jit_byte(buffer, 0x0F); jit_byte(buffer, 0xB6);
    jit_byte(buffer, 0x04); jit_byte(buffer, 0x11);
    if (ip->kind == LOOP_EVEN) {
        unsigned delta = ip[1].kind;
        unsigned divisor = delta & (0u - delta);
        if (divisor == 0) {
            jit_jump(buffer, bailout, fixups, fixup_count);
            return;
        }
        jit_byte(buffer, 0xA9); jit_u32(buffer, divisor - 1);
        jit_branch(buffer, 0x85, bailout, fixups, fixup_count);
        unsigned shift = 0;
        while ((1u << shift) != divisor) ++shift;
        if (shift) {
            jit_byte(buffer, 0xC1); jit_byte(buffer, 0xE8); jit_byte(buffer, shift);
        }
        jit_byte(buffer, 0x69); jit_byte(buffer, 0xC0);
        jit_u32(buffer, iteration_factor(delta / divisor));
        jit_byte(buffer, 0x25); jit_u32(buffer, 255 / divisor);
    } else {
        jit_byte(buffer, 0x69); jit_byte(buffer, 0xC0); jit_u32(buffer, ip[1].kind);
        jit_byte(buffer, 0x25); jit_u32(buffer, 255);
    }
    for (unsigned j = 0; j < ip[2].kind; ++j) {
        const Op *target = ip + 3 + j;
        /* edx = iterations * target delta; only its low byte is stored. */
        jit_byte(buffer, 0x69); jit_byte(buffer, 0xD0); jit_u32(buffer, target->kind);
        jit_cell_disp(buffer, 0x00, 2, (int32_t)target->aux - ip[1].aux);
    }
    jit_byte(buffer, 0x48); jit_byte(buffer, 0x69); jit_byte(buffer, 0xD0);
    jit_u32(buffer, ip->aux); /* rdx = iterations * steps per iteration */
    jit_byte(buffer, 0x49); jit_byte(buffer, 0x01); jit_byte(buffer, 0xD4);
    jit_program_steps(buffer, 1);
    if (ip->kind == LOOP_EVEN) {
        jit_byte(buffer, 0x6B); jit_byte(buffer, 0xC0); jit_byte(buffer, ip[1].kind);
        jit_cell_disp(buffer, 0x00, 0, 0);
    } else {
        jit_byte(buffer, 0x43); jit_byte(buffer, 0xC6); jit_byte(buffer, 0x04);
        jit_byte(buffer, 0x11); jit_byte(buffer, 0);
    }
}

/* Inline the common cache hit. A miss resumes at '[' so the interpreter can
 * record the result using the original instructions. Cache storage lives for
 * the whole native program and entries are checked before use. */
static void jit_cached_loop(JitBuffer *b, const Op *ip, LoopCache *cache,
                            size_t bailout, JitFixup *fixups, size_t *fixup_count)
{
    const LoopShape *shape = &cache->shapes[ip->aux];
    jit_program_test_cell(b);
    size_t zero = jit_local_branch(b, 0x84);
    jit_byte(b, 0x4B); jit_byte(b, 0x8D); jit_byte(b, 0x14); jit_byte(b, 0x2A);
    jit_byte(b, 0x48); jit_byte(b, 0x8D); jit_byte(b, 0x82); jit_u32(b, (uint32_t)shape->low);
    jit_byte(b, 0x4C); jit_byte(b, 0x39); jit_byte(b, 0xF0);
    jit_branch(b, 0x8C, bailout, fixups, fixup_count);
    jit_byte(b, 0x48); jit_byte(b, 0x8D); jit_byte(b, 0x82); jit_u32(b, (uint32_t)shape->high);
    jit_byte(b, 0x4C); jit_byte(b, 0x39); jit_byte(b, 0xF8);
    jit_branch(b, 0x8F, bailout, fixups, fixup_count);

    /* Pack the input bytes in the same order as loop_cells(). */
    jit_byte(b, 0x31); jit_byte(b, 0xC0);
    for (unsigned i = 0; i < shape->cells; ++i) {
        if (i) {
            jit_byte(b, 0x48); jit_byte(b, 0xC1); jit_byte(b, 0xE0); jit_byte(b, 8);
        }
        jit_byte(b, 0x43); jit_byte(b, 0x0F); jit_byte(b, 0xB6); jit_byte(b, 0x8C);
        jit_byte(b, 0x11); jit_u32(b, (uint32_t)(int32_t)shape->offsets[i]);
        jit_byte(b, 0x48); jit_byte(b, 0x09); jit_byte(b, 0xC8);
    }
    jit_byte(b, 0x48); jit_byte(b, 0x8D); jit_byte(b, 0x88); jit_u32(b, ip->aux);
    jit_byte(b, 0x48); jit_byte(b, 0xBA); jit_u64(b, UINT64_C(11400714819323198485));
    jit_byte(b, 0x48); jit_byte(b, 0x0F); jit_byte(b, 0xAF); jit_byte(b, 0xCA);
    jit_byte(b, 0x48); jit_byte(b, 0xC1); jit_byte(b, 0xE9); jit_byte(b, 64 - LOOP_RESULT_BITS);
    jit_byte(b, 0x48); jit_byte(b, 0xC1); jit_byte(b, 0xE1); jit_byte(b, 5);
    jit_byte(b, 0x48); jit_byte(b, 0xBA); jit_u64(b, (uint64_t)(uintptr_t)cache->results);
    jit_byte(b, 0x48); jit_byte(b, 0x01); jit_byte(b, 0xCA);
    jit_byte(b, 0x48); jit_byte(b, 0xB9); jit_u64(b, (uint64_t)(uintptr_t)shape);
    jit_byte(b, 0x48); jit_byte(b, 0x39); jit_byte(b, 0x0A);
    jit_branch(b, 0x85, bailout, fixups, fixup_count);
    jit_byte(b, 0x48); jit_byte(b, 0x39); jit_byte(b, 0x42); jit_byte(b, 0x08);
    jit_branch(b, 0x85, bailout, fixups, fixup_count);
    jit_byte(b, 0x4C); jit_byte(b, 0x03); jit_byte(b, 0x62); jit_byte(b, 0x18);
    jit_byte(b, 0x48); jit_byte(b, 0x8B); jit_byte(b, 0x42); jit_byte(b, 0x10);
    for (unsigned i = shape->cells; i > 0; --i) {
        jit_cell_disp(b, 0x88, 0, shape->offsets[i - 1]);
        if (i > 1) {
            jit_byte(b, 0x48); jit_byte(b, 0xC1); jit_byte(b, 0xE8); jit_byte(b, 8);
        }
    }
    jit_jump(b, (size_t)ip->v, fixups, fixup_count);
    jit_patch_local(b, zero, b->length);
    jit_program_steps(b, 1);
    jit_jump(b, (size_t)ip->v, fixups, fixup_count);
}

static void jit_load_cell(JitBuffer *b, unsigned reg, int32_t offset)
{
    jit_byte(b, 0x43); jit_byte(b, 0x0F); jit_byte(b, 0xB6);
    jit_byte(b, 0x84 | (reg << 3)); jit_byte(b, 0x11);
    jit_u32(b, (uint32_t)offset);
}

static void jit_zero_cell(JitBuffer *b, int32_t offset)
{
    jit_byte(b, 0x43); jit_byte(b, 0xC6); jit_byte(b, 0x84); jit_byte(b, 0x11);
    jit_u32(b, (uint32_t)offset); jit_byte(b, 0);
}

/* [[-] >[-] <] clears both cells only when the first is nonzero. */
static void jit_if_clear(JitBuffer *b, const Op *ip, size_t bailout,
                         JitFixup *fixups, size_t *fixup_count)
{
    int32_t d = ip[4].v;
    jit_load_cell(b, 0, 0);
    jit_byte(b, 0x85); jit_byte(b, 0xC0);
    size_t zero = jit_local_branch(b, 0x84);
    jit_byte(b, 0x4B); jit_byte(b, 0x8D); jit_byte(b, 0x14); jit_byte(b, 0x2A);
    jit_byte(b, 0x48); jit_byte(b, 0x8D); jit_byte(b, 0x92); jit_u32(b, (uint32_t)d);
    if (d < 0) {
        jit_byte(b, 0x4C); jit_byte(b, 0x39); jit_byte(b, 0xF2);
        jit_branch(b, 0x8C, bailout, fixups, fixup_count);
    } else {
        jit_byte(b, 0x4C); jit_byte(b, 0x39); jit_byte(b, 0xFA);
        jit_branch(b, 0x8F, bailout, fixups, fixup_count);
    }
    jit_load_cell(b, 1, d);
    jit_byte(b, 0x4D); jit_byte(b, 0x8D); jit_byte(b, 0x24); jit_byte(b, 0x44);
    jit_byte(b, 0x4D); jit_byte(b, 0x8D); jit_byte(b, 0x24); jit_byte(b, 0x4C);
    jit_program_steps(b, 4 + 2 * (uint64_t)(d < 0 ? -(int64_t)d : d));
    jit_zero_cell(b, 0); jit_zero_cell(b, d);
    jit_jump(b, (size_t)ip->v, fixups, fixup_count);
    jit_patch_local(b, zero, b->length);
    jit_program_steps(b, 1);
    jit_jump(b, (size_t)ip->v, fixups, fixup_count);
}

static int jit_has_avx2(void)
{
#if defined(_WIN32) && defined(PF_AVX2_INSTRUCTIONS_AVAILABLE)
    return IsProcessorFeaturePresent(PF_AVX2_INSTRUCTIONS_AVAILABLE) != 0;
#elif defined(__GNUC__) && !defined(_MSC_VER)
    return __builtin_cpu_supports("avx2") != 0;
#else
    return 0;
#endif
}

static void jit_scan_update_range(JitBuffer *b, int32_t d)
{
    jit_byte(b, 0x4B); jit_byte(b, 0x8D); jit_byte(b, 0x04); jit_byte(b, 0x2A);
    jit_byte(b, 0x4C); jit_byte(b, 0x39); jit_byte(b, d < 0 ? 0xF0 : 0xF8);
    jit_byte(b, 0x4C); jit_byte(b, 0x0F); jit_byte(b, d < 0 ? 0x4C : 0x4F);
    jit_byte(b, d < 0 ? 0xF0 : 0xF8);
}

/* For the common nine-cell stride, contiguous AVX2 loads cover sixteen
 * candidates. Mask out the intervening bytes before finding the first zero. */
static int jit_scan_nine(JitBuffer *b, const Op *ip, size_t bailout,
                         JitFixup *fixups, size_t *fixup_count)
{
    int32_t d = ip[1].v;
    if (d != 9 && d != -9) return 0;
    jit_program_steps(b, 1);
    jit_program_test_cell(b);
    size_t zero = jit_local_branch(b, 0x84);
    jit_byte(b, 0xC5); jit_byte(b, 0xDD); jit_byte(b, 0xEF); jit_byte(b, 0xE4);
    size_t again = b->length;
    jit_byte(b, 0x49); jit_byte(b, 0x8D); jit_byte(b, 0x92);
    jit_u32(b, (uint32_t)(d * 16));
    if (d > 0) {
        jit_byte(b, 0x4C); jit_byte(b, 0x39); jit_byte(b, 0xDA);
    } else {
        jit_byte(b, 0x48); jit_byte(b, 0x85); jit_byte(b, 0xD2);
    }
    size_t edge = jit_local_branch(b, d > 0 ? 0x83 : 0x88), edge2 = 0;
    if (d < 0) {
        jit_byte(b, 0x4C); jit_byte(b, 0x01); jit_byte(b, 0xEA);
        jit_byte(b, 0x49); jit_byte(b, 0x3B); jit_byte(b, 0x50); jit_byte(b, 0x38);
        edge2 = jit_local_branch(b, 0x8C);
    }
    size_t hit[4];
    for (unsigned i = 0; i < 4; ++i) {
        int32_t displacement = d > 0 ? 9 + (int32_t)(i / 2) * 72 + (int32_t)(i % 2) * 32 :
                                      -40 - (int32_t)(i / 2) * 72 - (int32_t)(i % 2) * 32;
        uint32_t mask = (d > 0 ? i % 2 : !(i % 2)) ? UINT32_C(0x80402010) :
                                                   UINT32_C(0x08040201);
        /* vmovdqu ymm0, [r9 + r10 + displacement] */
        jit_byte(b, 0xC4); jit_byte(b, 0x81); jit_byte(b, 0x7E); jit_byte(b, 0x6F);
        jit_byte(b, 0x84); jit_byte(b, 0x11); jit_u32(b, (uint32_t)displacement);
        jit_byte(b, 0xC5); jit_byte(b, 0xFD); jit_byte(b, 0x74); jit_byte(b, 0xC4);
        jit_byte(b, 0xC5); jit_byte(b, 0xFD); jit_byte(b, 0xD7); jit_byte(b, 0xC0);
        jit_byte(b, 0x25); jit_u32(b, mask);
        hit[i] = jit_local_branch(b, 0x85);
    }
    jit_byte(b, 0x49); jit_byte(b, 0x81); jit_byte(b, 0xC2); jit_u32(b, (uint32_t)(d * 16));
    jit_program_steps(b, 160);
    size_t repeat = jit_local_jump(b); jit_patch_local(b, repeat, again);
    size_t found[4];
    for (unsigned i = 0; i < 4; ++i) {
        jit_patch_local(b, hit[i], b->length);
        jit_byte(b, 0x0F); jit_byte(b, d > 0 ? 0xBC : 0xBD); jit_byte(b, 0xC0);
        if ((d > 0 && i % 2 == 1) || (d < 0 && i % 2 == 0)) {
            jit_byte(b, 0x83); jit_byte(b, 0xC0); jit_byte(b, 32);
        }
        jit_byte(b, 0xBA); jit_u32(b, (i / 2) * 8);
        if (d < 0) {
            jit_byte(b, 0xB9); jit_u32(b, 72);
            jit_byte(b, 0x29); jit_byte(b, 0xC1);
        } else {
            jit_byte(b, 0x89); jit_byte(b, 0xC1);
        }
        found[i] = jit_local_jump(b);
    }
    /* Divide an exact multiple of nine using its inverse modulo 2^32. */
    for (unsigned i = 0; i < 4; ++i) jit_patch_local(b, found[i], b->length);
    jit_byte(b, 0x69); jit_byte(b, 0xC9); jit_u32(b, UINT32_C(0x38E38E39));
    if (d > 0) { jit_byte(b, 0xFF); jit_byte(b, 0xC1); }
    jit_byte(b, 0x01); jit_byte(b, 0xD1);
    jit_byte(b, 0x89); jit_byte(b, 0xC8);
    jit_byte(b, 0x69); jit_byte(b, 0xC0); jit_u32(b, (uint32_t)d);
    jit_byte(b, 0x48); jit_byte(b, 0x63); jit_byte(b, 0xC0);
    jit_byte(b, 0x49); jit_byte(b, 0x01); jit_byte(b, 0xC2);
    jit_byte(b, 0x6B); jit_byte(b, 0xC9); jit_byte(b, 10);
    jit_byte(b, 0x49); jit_byte(b, 0x01); jit_byte(b, 0xCC);
    size_t done = b->length;
    jit_patch_local(b, zero, done);
    jit_byte(b, 0xC5); jit_byte(b, 0xF8); jit_byte(b, 0x77);
    jit_scan_update_range(b, d); jit_jump(b, (size_t)ip->v, fixups, fixup_count);
    jit_patch_local(b, edge, b->length); if (edge2) jit_patch_local(b, edge2, b->length);
    /* Near a tape edge, finish one candidate at a time instead of repeatedly
     * returning to C for a batch that does not fit. */
    jit_byte(b, 0xC5); jit_byte(b, 0xF8); jit_byte(b, 0x77);
    size_t scalar = b->length;
    jit_byte(b, 0x49); jit_byte(b, 0x8D); jit_byte(b, 0x92); jit_u32(b, (uint32_t)d);
    if (d > 0) {
        jit_byte(b, 0x4C); jit_byte(b, 0x39); jit_byte(b, 0xDA);
    } else {
        jit_byte(b, 0x48); jit_byte(b, 0x85); jit_byte(b, 0xD2);
    }
    size_t limit = jit_local_branch(b, d > 0 ? 0x83 : 0x88), limit2 = 0;
    if (d < 0) {
        jit_byte(b, 0x4C); jit_byte(b, 0x01); jit_byte(b, 0xEA);
        jit_byte(b, 0x49); jit_byte(b, 0x3B); jit_byte(b, 0x50); jit_byte(b, 0x38);
        limit2 = jit_local_branch(b, 0x8C);
    }
    jit_byte(b, 0x49); jit_byte(b, 0x81); jit_byte(b, 0xC2); jit_u32(b, (uint32_t)d);
    jit_program_steps(b, 10);
    jit_program_test_cell(b);
    size_t more = jit_local_branch(b, 0x85); jit_patch_local(b, more, scalar);
    size_t finished = jit_local_jump(b); jit_patch_local(b, finished, done);
    jit_patch_local(b, limit, b->length); if (limit2) jit_patch_local(b, limit2, b->length);
    jit_scan_update_range(b, d);
    jit_byte(b, 0x49); jit_byte(b, 0xFF); jit_byte(b, 0xCC);
    jit_jump(b, bailout, fixups, fixup_count);
    return 1;
}

static int jit_scan_loop(JitBuffer *b, const Op *ip, size_t bailout,
                         JitFixup *fixups, size_t *fixup_count)
{
    int32_t d = ip[1].v;
    uint64_t distance = (uint64_t)(d < 0 ? -(int64_t)d : d);
    if (distance >= INT32_MAX) return 0;
    jit_program_steps(b, 1);
    jit_program_test_cell(b);
    size_t zero = jit_local_branch(b, 0x84);
    jit_byte(b, 0x4B); jit_byte(b, 0x8D); jit_byte(b, 0x04); jit_byte(b, 0x2A);
    size_t again = b->length;
    jit_byte(b, 0x48); jit_byte(b, 0x8D); jit_byte(b, 0x90); jit_u32(b, (uint32_t)d);
    jit_byte(b, 0x4C); jit_byte(b, 0x39); jit_byte(b, d < 0 ? 0xF2 : 0xFA);
    size_t edge = jit_local_branch(b, d < 0 ? 0x8C : 0x8F);
    jit_byte(b, 0x48); jit_byte(b, 0x89); jit_byte(b, 0xD0);
    jit_byte(b, 0x49); jit_byte(b, 0x81); jit_byte(b, 0xC2); jit_u32(b, (uint32_t)d);
    jit_program_steps(b, distance + 1);
    jit_program_test_cell(b);
    size_t repeat = jit_local_branch(b, 0x85);
    jit_patch_local(b, repeat, again);
    jit_patch_local(b, zero, b->length);
    jit_jump(b, (size_t)ip->v, fixups, fixup_count);
    jit_patch_local(b, edge, b->length);
    /* The interpreter will evaluate '[' again at the current cell. */
    jit_byte(b, 0x49); jit_byte(b, 0xFF); jit_byte(b, 0xCC);
    jit_jump(b, bailout, fixups, fixup_count);
    return 1;
}

/* Recognize a nested loop that toggles a byte between u and (1-u) while
 * accumulating its values. Its two inner loops are simple transfers. */
static int jit_pair_loop(JitBuffer *b, const Op *p, const LoopShape *shape,
                         size_t bailout, JitFixup *fixups, size_t *fixup_count)
{
    static const unsigned char kinds[23] = {
        OP_JZ, OP_ADD, OP_MOVE, OP_ADD, OP_MOVE, OP_JZ, OP_MOVE, OP_ADD,
        OP_MOVE, OP_ADD, OP_MOVE, OP_ADD, OP_MOVE, OP_JNZ, OP_MOVE, OP_JZ,
        OP_ADD, OP_MOVE, OP_ADD, OP_MOVE, OP_JNZ, OP_MOVE, OP_JNZ
    };
    if (shape->count != 23) return 0;
    for (unsigned i = 0; i < 23; ++i) if (p[i].op != kinds[i]) return 0;
    if (p[1].v != -1 || p[3].v != 1 || p[4].v != 1 || p[6].v != -1 ||
        p[7].v != -1 || p[8].v != 1 || p[9].v != -1 || p[11].v != 1 ||
        (int64_t)p[10].v != -(int64_t)p[12].v || p[14].v != -1 ||
        p[16].v != -1 || p[17].v != 1 || p[18].v != 1 || p[19].v != -1 ||
        (int64_t)p[2].v != -(int64_t)p[21].v) return 0;
    int64_t a = p[2].v, c = a + 1 + p[10].v, other = a + 1;
    if (a < INT16_MIN || a > INT16_MAX || c < INT16_MIN || c > INT16_MAX ||
        other < INT16_MIN || other > INT16_MAX || a == 0 || other == 0 || c == 0 ||
        a == other || a == c || other == c) return 0;
    uint64_t inner = 0, base = 1;
    for (unsigned i = 1; i <= 21; ++i) {
        uint64_t v = p[i].op <= OP_MOVE ?
            (uint64_t)(p[i].v < 0 ? -(int64_t)p[i].v : p[i].v) : 1;
        if (i >= 6 && i <= 13) inner += v;
        else if (!(i >= 16 && i <= 20)) base += v;
    }
    if (inner > 65535 || base > 65535) return 0;
    jit_load_cell(b, 6, 0); /* esi = outer count */
    jit_byte(b, 0x85); jit_byte(b, 0xF6);
    size_t zero = jit_local_branch(b, 0x84);
    jit_byte(b, 0x4B); jit_byte(b, 0x8D); jit_byte(b, 0x14); jit_byte(b, 0x2A);
    jit_byte(b, 0x48); jit_byte(b, 0x8D); jit_byte(b, 0x82); jit_u32(b, (uint32_t)shape->low);
    jit_byte(b, 0x4C); jit_byte(b, 0x39); jit_byte(b, 0xF0);
    jit_branch(b, 0x8C, bailout, fixups, fixup_count);
    jit_byte(b, 0x48); jit_byte(b, 0x8D); jit_byte(b, 0x82); jit_u32(b, (uint32_t)shape->high);
    jit_byte(b, 0x4C); jit_byte(b, 0x39); jit_byte(b, 0xF8);
    jit_branch(b, 0x8F, bailout, fixups, fixup_count);
    jit_load_cell(b, 7, (int32_t)other); /* edi = b */
    jit_load_cell(b, 0, (int32_t)a);
    jit_byte(b, 0xFF); jit_byte(b, 0xC0); jit_byte(b, 0x29); jit_byte(b, 0xF8);
    jit_byte(b, 0x25); jit_u32(b, 255); /* eax = u */
    jit_byte(b, 0xB9); jit_u32(b, 1); jit_byte(b, 0x29); jit_byte(b, 0xC1);
    jit_byte(b, 0x81); jit_byte(b, 0xE1); jit_u32(b, 255); /* ecx = v */
    jit_byte(b, 0x89); jit_byte(b, 0xC2); /* edx = final b */
    jit_byte(b, 0xF7); jit_byte(b, 0xC6); jit_u32(b, 1);
    jit_byte(b, 0x0F); jit_byte(b, 0x44); jit_byte(b, 0xD1);
    jit_byte(b, 0x89); jit_byte(b, 0xF3); jit_byte(b, 0xFF); jit_byte(b, 0xCB);
    jit_byte(b, 0xD1); jit_byte(b, 0xEB);
    jit_byte(b, 0x0F); jit_byte(b, 0xAF); jit_byte(b, 0xCB);
    jit_byte(b, 0x89); jit_byte(b, 0xF3); jit_byte(b, 0xD1); jit_byte(b, 0xEB);
    jit_byte(b, 0x0F); jit_byte(b, 0xAF); jit_byte(b, 0xC3);
    jit_byte(b, 0x01); jit_byte(b, 0xC8); jit_byte(b, 0x01); jit_byte(b, 0xF8); /* sum b */
    jit_byte(b, 0x89); jit_byte(b, 0xC1); jit_byte(b, 0x29); jit_byte(b, 0xF9);
    jit_byte(b, 0x01); jit_byte(b, 0xD1); /* sum of transferred values */
    jit_cell_disp(b, 0x00, 0, (int32_t)c);
    jit_cell_disp(b, 0x88, 2, (int32_t)other);
    jit_zero_cell(b, (int32_t)a); jit_zero_cell(b, 0);
    jit_byte(b, 0x69); jit_byte(b, 0xC9); jit_u32(b, 5);
    jit_byte(b, 0x89); jit_byte(b, 0xF3); jit_byte(b, 0x69); jit_byte(b, 0xDB);
    jit_u32(b, (uint32_t)base);
    jit_byte(b, 0x01); jit_byte(b, 0xCB);
    jit_byte(b, 0x69); jit_byte(b, 0xC0); jit_u32(b, (uint32_t)inner);
    jit_byte(b, 0x01); jit_byte(b, 0xC3);
    jit_byte(b, 0x49); jit_byte(b, 0x01); jit_byte(b, 0xDC);
    jit_program_steps(b, 1);
    jit_jump(b, (size_t)p->v, fixups, fixup_count);
    jit_patch_local(b, zero, b->length);
    jit_program_steps(b, 1);
    jit_jump(b, (size_t)p->v, fixups, fixup_count);
    return 1;
}

static void jit_jump(JitBuffer *buffer, size_t target, JitFixup *fixups,
                     size_t *fixup_count)
{
    jit_byte(buffer, 0xE9);
    fixups[*fixup_count].displacement = buffer->length;
    fixups[*fixup_count].target = target;
    ++*fixup_count;
    jit_u32(buffer, 0);
}

static void jit_branch(JitBuffer *buffer, unsigned condition, size_t target,
                       JitFixup *fixups, size_t *fixup_count)
{
    jit_byte(buffer, 0x0F);
    jit_byte(buffer, condition);
    fixups[*fixup_count].displacement = buffer->length;
    fixups[*fixup_count].target = target;
    ++*fixup_count;
    jit_u32(buffer, 0);
}

static void *jit_allocate(size_t size)
{
#ifdef _WIN32
    return VirtualAlloc(NULL, size, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);
#elif defined(MAP_ANONYMOUS)
    void *code = mmap(NULL, size, PROT_READ | PROT_WRITE,
                      MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    return code == MAP_FAILED ? NULL : code;
#elif defined(MAP_ANON)
    void *code = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    return code == MAP_FAILED ? NULL : code;
#else
    (void)size;
    return NULL;
#endif
}

static int jit_seal(void *code, size_t size)
{
#ifdef _WIN32
    DWORD old_protect;
    if (!VirtualProtect(code, size, PAGE_EXECUTE_READ, &old_protect)) return -1;
    return FlushInstructionCache(GetCurrentProcess(), code, size) ? 0 : -1;
#else
    __builtin___clear_cache((char *)code, (char *)code + size);
    return mprotect(code, size, PROT_READ | PROT_EXEC);
#endif
}

static void jit_release(void *code, size_t size)
{
    if (code == NULL) return;
#ifdef _WIN32
    (void)size;
    VirtualFree(code, 0, MEM_RELEASE);
#else
    munmap(code, size);
#endif
}

static void jit_program_entry(JitBuffer *buffer, size_t target,
                              JitFixup *fixups, size_t *fixup_count)
{
    jit_byte(buffer, 0x53); /* rbx */
    jit_byte(buffer, 0x56); /* rsi */
    jit_byte(buffer, 0x57); /* rdi */
    jit_byte(buffer, 0x41); jit_byte(buffer, 0x54);
    jit_byte(buffer, 0x41); jit_byte(buffer, 0x55);
    jit_byte(buffer, 0x41); jit_byte(buffer, 0x56);
    jit_byte(buffer, 0x41); jit_byte(buffer, 0x57);
#ifdef _WIN32
    jit_byte(buffer, 0x49); jit_byte(buffer, 0x89); jit_byte(buffer, 0xC8);
#else
    jit_byte(buffer, 0x49); jit_byte(buffer, 0x89); jit_byte(buffer, 0xF8);
#endif
    jit_byte(buffer, 0x4D); jit_byte(buffer, 0x8B); jit_byte(buffer, 0x08);
    jit_byte(buffer, 0x4D); jit_byte(buffer, 0x8B); jit_byte(buffer, 0x50); jit_byte(buffer, 0x08);
    jit_byte(buffer, 0x4D); jit_byte(buffer, 0x8B); jit_byte(buffer, 0x58); jit_byte(buffer, 0x10);
    jit_byte(buffer, 0x4D); jit_byte(buffer, 0x8B); jit_byte(buffer, 0x68); jit_byte(buffer, 0x18);
    jit_byte(buffer, 0x4D); jit_byte(buffer, 0x8B); jit_byte(buffer, 0x70); jit_byte(buffer, 0x20);
    jit_byte(buffer, 0x4D); jit_byte(buffer, 0x8B); jit_byte(buffer, 0x78); jit_byte(buffer, 0x28);
    jit_byte(buffer, 0x4D); jit_byte(buffer, 0x8B); jit_byte(buffer, 0x60); jit_byte(buffer, 0x30);
    jit_jump(buffer, target, fixups, fixup_count);
}

static void jit_program_save(JitBuffer *buffer)
{
    jit_byte(buffer, 0x4D); jit_byte(buffer, 0x89); jit_byte(buffer, 0x50); jit_byte(buffer, 0x08);
    jit_byte(buffer, 0x4D); jit_byte(buffer, 0x89); jit_byte(buffer, 0x70); jit_byte(buffer, 0x20);
    jit_byte(buffer, 0x4D); jit_byte(buffer, 0x89); jit_byte(buffer, 0x78); jit_byte(buffer, 0x28);
    jit_byte(buffer, 0x4D); jit_byte(buffer, 0x89); jit_byte(buffer, 0x60); jit_byte(buffer, 0x30);
    jit_byte(buffer, 0x41); jit_byte(buffer, 0x5F);
    jit_byte(buffer, 0x41); jit_byte(buffer, 0x5E);
    jit_byte(buffer, 0x41); jit_byte(buffer, 0x5D);
    jit_byte(buffer, 0x41); jit_byte(buffer, 0x5C);
    jit_byte(buffer, 0x5F); jit_byte(buffer, 0x5E); jit_byte(buffer, 0x5B);
    jit_byte(buffer, 0xC3);
}

/* Compile a straight-line run using offsets from the starting pointer.
 * All additions commute within the run; the span still includes every
 * intermediate pointer position for bounds and tape statistics. */
static int jit_straight_line(JitBuffer *b, const Op *ops, size_t first, size_t end,
                             size_t bailout, JitFixup *fixups, size_t *fixup_count)
{
    int64_t pos = 0, low = 0, high = 0;
    uint64_t steps = 0;
    for (size_t i = first; i < end; ++i) {
        int64_t v = ops[i].v;
        steps += (uint64_t)(v < 0 ? -v : v);
        if (ops[i].op == OP_MOVE) {
            pos += v;
            if (pos < INT32_MIN || pos > INT32_MAX) return 0;
            if (pos < low) low = pos;
            if (pos > high) high = pos;
        }
    }
    if (low < 0) {
        /* rax = off + low; check allocation and logical lower bound. */
        jit_byte(b, 0x49); jit_byte(b, 0x8D); jit_byte(b, 0x82); jit_u32(b, (uint32_t)low);
        jit_byte(b, 0x48); jit_byte(b, 0x85); jit_byte(b, 0xC0);
        jit_branch(b, 0x88, bailout, fixups, fixup_count);
        jit_byte(b, 0x4C); jit_byte(b, 0x01); jit_byte(b, 0xE8);
        jit_byte(b, 0x49); jit_byte(b, 0x3B); jit_byte(b, 0x40); jit_byte(b, 0x38);
        jit_branch(b, 0x8C, bailout, fixups, fixup_count);
    }
    if (high > 0) {
        jit_byte(b, 0x49); jit_byte(b, 0x8D); jit_byte(b, 0x82); jit_u32(b, (uint32_t)high);
        jit_byte(b, 0x4C); jit_byte(b, 0x39); jit_byte(b, 0xD8);
        jit_branch(b, 0x83, bailout, fixups, fixup_count);
    }
    if (low || high) {
        jit_byte(b, 0x4B); jit_byte(b, 0x8D); jit_byte(b, 0x04); jit_byte(b, 0x2A);
        if (low < 0) {
            jit_byte(b, 0x48); jit_byte(b, 0x8D); jit_byte(b, 0x90); jit_u32(b, (uint32_t)low);
            jit_byte(b, 0x4C); jit_byte(b, 0x39); jit_byte(b, 0xF2);
            jit_byte(b, 0x4C); jit_byte(b, 0x0F); jit_byte(b, 0x4C); jit_byte(b, 0xF2);
        }
        if (high > 0) {
            jit_byte(b, 0x48); jit_byte(b, 0x8D); jit_byte(b, 0x90); jit_u32(b, (uint32_t)high);
            jit_byte(b, 0x4C); jit_byte(b, 0x39); jit_byte(b, 0xFA);
            jit_byte(b, 0x4C); jit_byte(b, 0x0F); jit_byte(b, 0x4F); jit_byte(b, 0xFA);
        }
    }
    pos = 0;
    for (size_t i = first; i < end; ++i) {
        if (ops[i].op == OP_MOVE) pos += ops[i].v;
        else if ((unsigned char)ops[i].v) {
            if (pos) {
                jit_byte(b, 0x43); jit_byte(b, 0x80); jit_byte(b, 0x84); jit_byte(b, 0x11);
                jit_u32(b, (uint32_t)pos);
            } else {
                jit_byte(b, 0x43); jit_byte(b, 0x80); jit_byte(b, 0x04); jit_byte(b, 0x11);
            }
            jit_byte(b, (unsigned char)ops[i].v);
        }
    }
    if (pos) {
        jit_byte(b, 0x49); jit_byte(b, 0x81); jit_byte(b, 0xC2); jit_u32(b, (uint32_t)pos);
    }
    jit_program_steps(b, steps);
    return 1;
}

static void jit_program_destroy(JitProgram *program)
{
    jit_release(program->code, program->code_size);
    free(program->entries);
    memset(program, 0, sizeof(*program));
}

static int jit_compile_program(const Op *ops, size_t count, LoopCache *cache,
                               JitProgram *program)
{
    size_t *positions = NULL;
    size_t *entry_offsets = NULL;
    JitFixup *fixups = NULL;
    size_t fixup_capacity, fixup_count = 0;
    JitBuffer buffer;
    unsigned char *code = NULL;
    void *executable = NULL;
    int avx2 = jit_has_avx2();
    if (count == 0 || count > 100000) return -1;
    positions = (size_t *)calloc(count * 2 + 2, sizeof(*positions));
    entry_offsets = (size_t *)malloc(count * sizeof(*entry_offsets));
    fixup_capacity = count * 8 + 8;
    fixups = (JitFixup *)malloc(fixup_capacity * sizeof(*fixups));
    code = (unsigned char *)malloc(count * 256 + 512);
    if (positions == NULL || entry_offsets == NULL || fixups == NULL || code == NULL)
        goto fail;
    buffer.data = code;
    buffer.length = 0;
    for (size_t pc = 0; pc < count; ++pc) {
        entry_offsets[pc] = buffer.length;
        jit_program_entry(&buffer, pc, fixups, &fixup_count);
    }
    for (size_t pc = 0; pc < count; ++pc) {
        const Op *op = &ops[pc];
        positions[pc] = buffer.length;
        if (op->op == OP_ADD || op->op == OP_MOVE) {
            size_t end = pc + 1;
            while (end < count && (ops[end].op == OP_ADD || ops[end].op == OP_MOVE)) ++end;
            for (size_t i = pc + 1; i < end; ++i) {
                positions[i] = buffer.length;
                entry_offsets[i] = SIZE_MAX;
            }
            if (!jit_straight_line(&buffer, ops, pc, end, count + 1 + pc,
                                   fixups, &fixup_count)) goto fail;
            pc = end - 1;
        } else if (op->op == OP_IN || op->op == OP_OUT) {
            jit_jump(&buffer, count + 1 + pc, fixups, &fixup_count);
        } else if (op->op == OP_JZ && op->kind == LOOP_CACHED && cache != NULL &&
                   cache->shapes[op->aux].byte_loop.kind == BYTE_LOOP_NONE) {
            if (!jit_pair_loop(&buffer, op, &cache->shapes[op->aux], count + 1 + pc,
                               fixups, &fixup_count))
                jit_cached_loop(&buffer, op, cache, count + 1 + pc, fixups, &fixup_count);
        } else if (op->op == OP_JZ &&
                   (op->kind == LOOP_CACHED || op->kind == LOOP_WALK)) {
            jit_jump(&buffer, count + 1 + pc, fixups, &fixup_count);
        } else if (op->op == OP_JZ && op->kind == LOOP_SCAN &&
                   op[1].v != INT32_MIN && op[1].v != INT32_MAX) {
            size_t close = (size_t)op->v - 1;
            for (size_t skipped = pc + 1; skipped <= close; ++skipped) {
                positions[skipped] = buffer.length;
                entry_offsets[skipped] = SIZE_MAX;
            }
            if (!(avx2 && jit_scan_nine(&buffer, op, count + 1 + pc,
                                                fixups, &fixup_count)))
                (void)jit_scan_loop(&buffer, op, count + 1 + pc, fixups, &fixup_count);
            pc = close;
        } else if (op->op == OP_JZ && op->kind == LOOP_IF_CLEAR) {
            size_t close = (size_t)op->v - 1;
            for (size_t skipped = pc + 1; skipped <= close; ++skipped) {
                positions[skipped] = buffer.length;
                entry_offsets[skipped] = SIZE_MAX;
            }
            jit_if_clear(&buffer, op, count + 1 + pc, fixups, &fixup_count);
            pc = close;
        } else if (op->op == OP_JZ &&
                   (op->kind == LOOP_LINEAR || op->kind == LOOP_EVEN)) {
            size_t close = (size_t)op->v - 1;
            for (size_t skipped = pc + 1; skipped <= close; ++skipped) {
                positions[skipped] = buffer.length;
                entry_offsets[skipped] = SIZE_MAX;
            }
            jit_linear_loop(&buffer, op, count + 1 + pc, fixups, &fixup_count);
            pc = close;
        } else if (op->op == OP_JZ && op->kind == LOOP_CLEAR) {
            size_t close = (size_t)op->v - 1;
            for (size_t skipped = pc + 1; skipped <= close; ++skipped) {
                positions[skipped] = buffer.length;
                entry_offsets[skipped] = SIZE_MAX;
            }
            jit_program_steps(&buffer, 1);
            jit_byte(&buffer, 0x43); jit_byte(&buffer, 0x0F); jit_byte(&buffer, 0xB6);
            jit_byte(&buffer, 0x04); jit_byte(&buffer, 0x11);
            jit_byte(&buffer, 0x4D); jit_byte(&buffer, 0x8D); jit_byte(&buffer, 0x64);
            jit_byte(&buffer, 0x44); jit_byte(&buffer, 0x00);
            jit_byte(&buffer, 0x43); jit_byte(&buffer, 0xC6); jit_byte(&buffer, 0x04);
            jit_byte(&buffer, 0x11); jit_byte(&buffer, 0x00);
            pc = close;
        } else if (op->op == OP_JZ || op->op == OP_JNZ) {
            jit_program_steps(&buffer, 1);
            jit_program_test_cell(&buffer);
            jit_branch(&buffer, op->op == OP_JZ ? 0x84 : 0x85,
                       (size_t)op->v, fixups, &fixup_count);
        } else {
            goto fail;
        }
    }
    positions[count] = buffer.length;
    jit_byte(&buffer, 0xB8); jit_u32(&buffer, 0);
    jit_jump(&buffer, count * 2 + 1, fixups, &fixup_count);
    for (size_t pc = 0; pc < count; ++pc) {
        if (ops[pc].op != OP_ADD && ops[pc].op != OP_MOVE &&
            ops[pc].op != OP_IN && ops[pc].op != OP_OUT &&
            !(ops[pc].op == OP_JZ &&
              (ops[pc].kind == LOOP_LINEAR || ops[pc].kind == LOOP_EVEN ||
               ops[pc].kind == LOOP_IF_CLEAR || ops[pc].kind == LOOP_SCAN ||
               ops[pc].kind == LOOP_CACHED ||
               ops[pc].kind == LOOP_WALK)))
            continue;
        positions[count + 1 + pc] = buffer.length;
        jit_byte(&buffer, 0xB8); jit_u32(&buffer, (uint32_t)(pc + 1));
        jit_jump(&buffer, count * 2 + 1, fixups, &fixup_count);
    }
    positions[count * 2 + 1] = buffer.length;
    jit_program_save(&buffer);
    for (size_t j = 0; j < fixup_count; ++j) {
        size_t after = fixups[j].displacement + sizeof(int32_t);
        size_t target = positions[fixups[j].target];
        int32_t displacement = (int32_t)((int64_t)target - (int64_t)after);
        memcpy(buffer.data + fixups[j].displacement, &displacement, sizeof(displacement));
    }
    executable = jit_allocate(buffer.length);
    if (executable == NULL) goto fail;
    memcpy(executable, buffer.data, buffer.length);
    if (jit_seal(executable, buffer.length) != 0) goto fail;
    program->entries = (JitEntryFn *)malloc(count * sizeof(*program->entries));
    if (program->entries == NULL) goto fail;
    for (size_t pc = 0; pc < count; ++pc)
        program->entries[pc] = entry_offsets[pc] == SIZE_MAX ? NULL :
            (JitEntryFn)((unsigned char *)executable + entry_offsets[pc]);
    program->code = executable;
    program->code_size = buffer.length;
    free(code); free(positions); free(entry_offsets); free(fixups);
    return 0;
fail:
    if (executable != NULL) jit_release(executable, buffer.length);
    free(code); free(positions); free(entry_offsets); free(fixups);
    return -1;
}

#else
#define BF_JIT_X64 0
typedef struct {
    unsigned char *mem;
    size_t off, cap;
    int64_t lo, min_addr, max_addr;
    uint64_t steps;
    int64_t lower;
} JitState;
typedef size_t (*JitEntryFn)(JitState *);
typedef struct {
    void *code;
    size_t code_size;
    JitEntryFn *entries;
} JitProgram;
static int jit_compile_program(const Op *ops, size_t count, LoopCache *cache,
                               JitProgram *program)
{
    (void)ops;
    (void)count;
    (void)cache;
    memset(program, 0, sizeof(*program));
    return -1;
}
static void jit_program_destroy(JitProgram *program)
{
    (void)program;
}
static void jit_release(void *code, size_t size)
{
    (void)code;
    (void)size;
}
#endif
