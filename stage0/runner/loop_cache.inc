/* 小型嵌套循环的结果缓存。只在快速执行器中使用，只记录完整执行的循环。
 * 形状表和结果表均为定长；冲突最多丢失一次加速机会。 */
#define LOOP_MAX_OPS 128
#define LOOP_MAX_CELLS 8
#define LOOP_SHAPES 1024
#define LOOP_RESULT_BITS 16
#define LOOP_RESULTS (1u << LOOP_RESULT_BITS)

typedef struct {
    const Op *code;
    size_t count;
    int16_t low, high;
    int16_t offsets[LOOP_MAX_CELLS];
    unsigned cells;
    ByteLoop byte_loop;
    WalkLoop walk;
} LoopShape;

typedef struct {
    const LoopShape *shape;
    uint64_t input, output, steps;
} LoopResult;

typedef struct {
    LoopShape shapes[LOOP_SHAPES];
    LoopResult results[LOOP_RESULTS];
} LoopCache;

/* 必须无 I/O，且每一层括号都回到自己的起点。这样不论实际走哪些
 * 分支，所有读写地址都在静态集合内，整段执行对外只影响这些字节和步数。 */
static void prepare_cache(LoopCache **cache, Op *ip, size_t count)
{
    LoopShape shape = {0};
    int16_t stack[LOOP_MAX_OPS];
    size_t depth = 0;
    int64_t pos = 0;
    int unbalanced = 0;
    int too_many_cells = 0;
    uint32_t hash = 0;
    ip->kind = LOOP_UNCACHED;
    for (size_t j = 0; j < count; ++j) {
        const Op *op = &ip[j];
        if (op->op == OP_IN || op->op == OP_OUT) return;
        hash = hash * 31u + op->op;
        if (op->op == OP_ADD || op->op == OP_MOVE) hash = hash * 31u + (uint32_t)op->v;
        if (op->op == OP_MOVE) {
            pos += op->v;
            if (pos < INT16_MIN || pos > INT16_MAX) too_many_cells = 1;
            else {
                if (pos < shape.low) shape.low = (int16_t)pos;
                if (pos > shape.high) shape.high = (int16_t)pos;
            }
            continue;
        }
        if (op->op == OP_JZ) stack[depth++] = (int16_t)pos;
        if (op->op == OP_JNZ && stack[--depth] != pos) unbalanced = 1;
        if (too_many_cells) continue;
        unsigned k = 0;
        while (k < shape.cells && shape.offsets[k] != pos) ++k;
        if (k == shape.cells) {
            if (k == LOOP_MAX_CELLS) too_many_cells = 1;
            else shape.offsets[shape.cells++] = (int16_t)pos;
        }
    }
    int walking = pos && decode_walk_loop(ip, count, &shape.walk);
    if (!walking && too_many_cells) return;
    if (!walking && unbalanced) {
        if (!decode_byte_loop(ip, count, &shape.byte_loop) || shape.low == INT16_MIN) return;
        --shape.low; /* The second branch can reach one cell below its nominal path. */
    }
    if (*cache == NULL) {
        *cache = (LoopCache *)calloc(1, sizeof(LoopCache));
        if (*cache == NULL) return;
    }
    /* 编译器会反复生成同一段 BF。跳转绝对下标不同，配对由括号序列唯一决定。 */
    unsigned slot = (hash ^ (hash >> 16)) % LOOP_SHAPES;
    LoopShape *saved = &(*cache)->shapes[slot];
    if (saved->code == NULL) {
        shape.code = ip;
        shape.count = count;
        *saved = shape;
    } else {
        if (saved->count != count) return;
        for (size_t j = 0; j < count; ++j) {
            if (saved->code[j].op != ip[j].op) return;
            if ((ip[j].op == OP_ADD || ip[j].op == OP_MOVE) &&
                saved->code[j].v != ip[j].v) return;
        }
    }
    ip->kind = walking ? LOOP_WALK : LOOP_CACHED;
    ip->aux = (uint16_t)slot;
}

static uint64_t loop_cells(const LoopShape *shape, const unsigned char *cell)
{
    uint64_t values = 0;
    for (unsigned j = 0; j < shape->cells; ++j)
        values = (values << 8) | cell[shape->offsets[j]];
    return values;
}

/* 一次只记录一个循环，内层照常执行。命中必须逐字节相等，且整段已在
 * 访问区间和步数预算内；这也保证记录期间磁带不会扩容。 */
static uint64_t cached_loop(LoopCache *cache, const Op *ip, unsigned char *cell,
                            int64_t left, int64_t right, uint64_t steps, uint64_t budget,
                            LoopResult **pending)
{
    const LoopShape *shape = &cache->shapes[ip->aux];
    if (shape->low < left || shape->high > right) return 0;
    if (shape->byte_loop.kind != BYTE_LOOP_NONE)
        return run_byte_loop(&shape->byte_loop, cell, budget);
    uint64_t input = loop_cells(shape, cell);
    uint64_t hash = (input + ip->aux) * UINT64_C(11400714819323198485);
    LoopResult *entry = &cache->results[hash >> (64 - LOOP_RESULT_BITS)];
    if (entry->shape == shape && entry->input == input) {
        if (entry->steps > budget) return 0;
        uint64_t output = entry->output;
        for (unsigned j = shape->cells; j > 0; --j) {
            cell[shape->offsets[j - 1]] = (unsigned char)output;
            output >>= 8;
        }
        return entry->steps;
    }
    entry->shape = shape;
    entry->input = input;
    entry->steps = steps;
    *pending = entry;
    return 0;
}
