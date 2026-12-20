/* Bounded, lazy native compilation for programs too large for one JIT. */
#define JIT_CHUNK_SHIFT 10
#define JIT_CHUNK_OPS (1u << JIT_CHUNK_SHIFT)
#define JIT_CHUNK_HOT 64
#define JIT_CHUNK_SLOTS 16
#define JIT_CHUNK_BYTES (32u << 20)

typedef struct {
    JitProgram program;
    uint16_t heat_pc[JIT_CHUNK_SLOTS];
    uint8_t heat[JIT_CHUNK_SLOTS];
    int attempted;
} JitChunk;

typedef struct {
    JitChunk *items;
    size_t count, code_bytes, compiled;
} JitChunks;

static void jit_chunks_init(JitChunks *chunks, size_t n_ops)
{
#if BF_JIT_X64
    chunks->count = (n_ops + JIT_CHUNK_OPS - 1) >> JIT_CHUNK_SHIFT;
    chunks->items = (JitChunk *)calloc(chunks->count, sizeof(*chunks->items));
    if (chunks->items == NULL) chunks->count = 0;
#else
    (void)chunks;
    (void)n_ops;
#endif
}

/* Branches that leave the chunk become interpreter exits at the original
 * instruction. The interpreter executes that instruction before reentry. */
static void jit_chunks_touch(JitChunks *chunks, Op *ops, size_t n_ops, size_t pc,
                             int fold, LoopCache **cache)
{
    if (chunks->items == NULL || pc >= n_ops) return;
    JitChunk *chunk = &chunks->items[pc >> JIT_CHUNK_SHIFT];
    if (chunk->attempted) return;
    unsigned offset = (unsigned)(pc & (JIT_CHUNK_OPS - 1));
    unsigned slot = (offset ^ (offset >> 4)) & (JIT_CHUNK_SLOTS - 1);
    if (chunk->heat_pc[slot] != offset + 1) {
        chunk->heat_pc[slot] = (uint16_t)(offset + 1);
        chunk->heat[slot] = 0;
    }
    if (++chunk->heat[slot] < JIT_CHUNK_HOT) return;
    chunk->attempted = 1;
    if (chunks->code_bytes >= JIT_CHUNK_BYTES) return;

    size_t start = pc & ~(size_t)(JIT_CHUNK_OPS - 1);
    size_t count = n_ops - start;
    if (count > JIT_CHUNK_OPS) count = JIT_CHUNK_OPS;
    size_t end = start + count;
    Op *local = (Op *)malloc(count * sizeof(*local));
    if (local == NULL) return;

    /* Classify inside out, keeping metadata on the original operations so
     * subsequent interpreter runs and other chunks see the same shapes. */
    if (fold) {
        for (size_t i = end; i > start; --i) {
            Op *ip = &ops[i - 1];
            if (ip->op == OP_JZ && ip->kind == LOOP_UNCLASSIFIED &&
                (size_t)ip->v <= end) {
                ip->kind = LOOP_NORMAL;
                classify_loop(ip, (size_t)ip->v - (i - 1));
            }
        }
        for (size_t i = start; i < end; ++i) {
            Op *ip = &ops[i];
            if (ip->op != OP_JZ || ip->kind != LOOP_NORMAL || (size_t)ip->v > end)
                continue;
            size_t length = (size_t)ip->v - i;
            if (length >= 12 && length <= LOOP_MAX_OPS)
                prepare_cache(cache, ip, length);
        }
    }
    /* Keep every branch whose destination is inside this block. A branch
     * that leaves the block must stop before the instruction: the interpreter
     * then performs the original jump and can continue in another chunk. */
    for (size_t i = 0; i < count; ++i) {
        Op op = ops[start + i];
        if (op.op == OP_JZ || op.op == OP_JNZ) {
            size_t target = (size_t)op.v;
            if (target < start || target > end ||
                (op.op == OP_JNZ && target == end)) {
                /* A branch that leaves this block must be interpreted at its
                 * original address. A sentinel input op makes the native
                 * block return with the interpreter PC at the original op. */
                op.op = OP_IN;
                op.v = 0;
            } else {
                op.v -= (int32_t)start;
                if (op.op == OP_JZ && op.kind == LOOP_UNCLASSIFIED)
                    op.kind = LOOP_NORMAL;
            }
        }
        local[i] = op;
    }
    if (jit_compile_program(local, count, *cache, &chunk->program) == 0) {
        if (chunk->program.code_size > JIT_CHUNK_BYTES - chunks->code_bytes) {
            jit_program_destroy(&chunk->program);
        } else {
            chunks->code_bytes += chunk->program.code_size;
            ++chunks->compiled;
        }
    }
    free(local);
}

static JitEntryFn jit_chunks_entry(const JitChunks *chunks, size_t pc)
{
    if (chunks->items == NULL || (pc >> JIT_CHUNK_SHIFT) >= chunks->count) return NULL;
    const JitProgram *p = &chunks->items[pc >> JIT_CHUNK_SHIFT].program;
    return p->entries != NULL ? p->entries[pc & (JIT_CHUNK_OPS - 1)] : NULL;
}

static void jit_chunks_destroy(JitChunks *chunks)
{
    for (size_t i = 0; i < chunks->count; ++i)
        if (chunks->items[i].program.entries != NULL)
            jit_program_destroy(&chunks->items[i].program);
    free(chunks->items);
    memset(chunks, 0, sizeof(*chunks));
}
