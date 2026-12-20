/* Exact folded Brainfuck patterns for paired decrements. Unlike the regular
 * loop cache, these loops have inner brackets that end at a different cell. */
typedef struct {
    uint16_t pair_cost, tail_cost;
    int8_t flag, join, operand, result;
    uint8_t kind;
} ByteLoop;

enum { BYTE_LOOP_NONE, BYTE_LOOP_HALF, BYTE_LOOP_LT, BYTE_LOOP_GE };

typedef struct {
    uint8_t op, cell;
    int8_t delta;
} ByteToken;

static int match_byte_loop(const Op *ip, size_t count, const ByteToken *pattern,
                           size_t length, int *cells)
{
    size_t token = 0;
    int pos = 0;
    for (unsigned i = 0; i < 5; ++i) cells[i] = 128;
    for (size_t i = 1; i + 1 < count; ++i) {
        const Op *op = &ip[i];
        if (op->op == OP_MOVE) {
            if (op->v < -127 || op->v > 127) return 0;
            pos += op->v;
            if (pos < -127 || pos > 127) return 0;
            continue;
        }
        if (token == length || op->op != pattern[token].op ||
            (op->op == OP_ADD && op->v != pattern[token].delta)) return 0;
        unsigned symbol = pattern[token++].cell;
        int *cell = &cells[symbol];
        if (*cell == 128) *cell = pos;
        if (*cell != pos) return 0;
        /* The preceding conditional moves by one only in its body. The
         * second conditional sees join on that path and flag on the other.
         * For its body, follow the path starting at flag. */
        if (op->op == OP_JZ && symbol == 2) --pos;
    }
    if (token != length || pos != 0 || cells[0] != 0) return 0;
    for (unsigned i = 0; i < 5; ++i) {
        for (unsigned j = 0; j < i; ++j) if (cells[i] == cells[j]) return 0;
    }
    return 1;
}

/* Evaluate a matched loop with one pair or one tail and zeroed temporaries.
 * This measures the command count without duplicating the pointer distances
 * and branch offsets from the generated program. */
static unsigned byte_loop_cost(const Op *ip, size_t count, int operand,
                               unsigned input, unsigned other)
{
    unsigned char tape[255] = {0};
    const size_t start = (size_t)ip[count - 1].v - 1;
    unsigned steps = 0;
    int pos = 127;
    tape[pos] = (unsigned char)input;
    tape[pos + operand] = (unsigned char)other;
    for (size_t ticks = 0, pc = 0; pc < count && ticks < count * 2; ++ticks) {
        const Op *op = &ip[pc++];
        if (op->op == OP_ADD || op->op == OP_MOVE) {
            steps += (unsigned)(op->v < 0 ? -op->v : op->v);
            if (op->op == OP_ADD) tape[pos] = (unsigned char)(tape[pos] + op->v);
            else pos += op->v;
        } else {
            ++steps;
            if ((op->op == OP_JZ) == (tape[pos] == 0))
                pc = (size_t)op->v - start;
        }
        if (pc == count) return steps;
    }
    return 0;
}

static int decode_byte_loop(const Op *ip, size_t count, ByteLoop *loop)
{
    /* Cell 0 controls the outer loop. Cells 1 and 2 are the flag and join. */
#define DEC(i) {OP_ADD, i, -1}
#define INC(i) {OP_ADD, i, 1}
#define OPEN(i) {OP_JZ, i, 0}
#define CLOSE(i) {OP_JNZ, i, 0}
#define ZERO(i) OPEN(i), DEC(i), CLOSE(i)
    static const ByteToken half[] = {
        DEC(0), ZERO(1), INC(1), OPEN(0), DEC(0), INC(3), ZERO(1), CLOSE(1),
        OPEN(2), ZERO(1), INC(4), CLOSE(2)
    };
    static const ByteToken compare[] = {
        DEC(0), ZERO(1), INC(1), OPEN(3), DEC(3), ZERO(1), CLOSE(1),
        OPEN(2), ZERO(1), ZERO(0), ZERO(4), INC(4), CLOSE(2)
    };
    static const ByteToken compare_inverse[] = {
        DEC(0), ZERO(1), INC(1), OPEN(3), DEC(3), ZERO(1), CLOSE(1),
        OPEN(2), ZERO(1), ZERO(0), ZERO(4), CLOSE(2)
    };
#undef DEC
#undef INC
#undef OPEN
#undef CLOSE
#undef ZERO
    unsigned pair, tail;
    int cells[5];
    if (count < 23 || count > 64) return 0;
    if (match_byte_loop(ip, count, half, sizeof(half) / sizeof(*half), cells)) {
        if (cells[1] != 1 || cells[2] != 2) return 0;
        loop->kind = BYTE_LOOP_HALF;
        pair = byte_loop_cost(ip, count, cells[3], 2, 0);
        tail = byte_loop_cost(ip, count, cells[3], 1, 0);
    } else {
        if (match_byte_loop(ip, count, compare, sizeof(compare) / sizeof(*compare), cells))
            loop->kind = BYTE_LOOP_LT;
        else if (match_byte_loop(ip, count, compare_inverse,
                                 sizeof(compare_inverse) / sizeof(*compare_inverse), cells))
            loop->kind = BYTE_LOOP_GE;
        else return 0;
        if (cells[1] != cells[3] + 1 || cells[2] != cells[3] + 2) return 0;
        pair = byte_loop_cost(ip, count, cells[3], 1, 1);
        tail = byte_loop_cost(ip, count, cells[3], 1, 0);
    }
    if (pair < 2 || tail < 2 || pair > UINT16_MAX || tail > UINT16_MAX) return 0;
    loop->pair_cost = (uint16_t)(pair - 1);
    loop->tail_cost = (uint16_t)(tail - 1);
    loop->flag = (int8_t)cells[1];
    loop->join = (int8_t)cells[2];
    loop->operand = (int8_t)cells[3];
    loop->result = (int8_t)cells[4];
    return 1;
}

static uint64_t run_byte_loop(const ByteLoop *loop, unsigned char *cell, uint64_t budget)
{
    unsigned x = cell[0], y = cell[loop->operand];
    unsigned result = cell[loop->result];
    uint64_t cost;
    if (cell[loop->flag] || cell[loop->join]) return 0;
    if (loop->kind == BYTE_LOOP_HALF) {
        cost = 1 + (x >> 1) * loop->pair_cost + (x & 1) * loop->tail_cost;
        if (cost > budget) return 0;
        cell[loop->operand] = (unsigned char)(y + (x >> 1));
        cell[loop->result] = (unsigned char)(result + (x & 1));
    } else {
        unsigned pairs = x < y ? x : y;
        cost = 1 + pairs * loop->pair_cost;
        if (x > y) cost += loop->tail_cost + 2 * (x - y - 1 + result);
        if (cost > budget) return 0;
        cell[loop->operand] = (unsigned char)(y - pairs);
        if (x > y) cell[loop->result] = loop->kind == BYTE_LOOP_LT;
    }
    cell[0] = 0;
    return cost;
}
