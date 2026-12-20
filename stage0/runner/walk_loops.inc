/* Fold a moving loop whose body consists of byte additions and simple
 * transfers. The interpreter still checks the tape and step limits at each
 * iteration and can resume with the original instructions. */
#define WALK_MAX_EFFECTS 12

typedef struct {
    int32_t source, dest;
    int32_t amount;
    uint64_t transfer_steps; /* zero for an ordinary add */
} WalkEffect;

typedef struct {
    int32_t stride, low, high;
    unsigned count;
    uint64_t base_steps, max_steps;
    WalkEffect effects[WALK_MAX_EFFECTS];
} WalkLoop;

static int decode_walk_loop(const Op *ip, size_t count, WalkLoop *walk)
{
    int64_t pos = 0, low = 0, high = 0;
    uint64_t base = 1, extra = 0;
    unsigned effects = 0;
    for (size_t j = 1; j + 1 < count; ++j) {
        const Op *op = &ip[j];
        if (op->op == OP_MOVE) {
            pos += op->v;
            base += (uint64_t)(op->v < 0 ? -(int64_t)op->v : op->v);
            if (pos < low) low = pos;
            if (pos > high) high = pos;
            if (pos < INT32_MIN || pos > INT32_MAX) return 0;
            continue;
        }
        if (effects == WALK_MAX_EFFECTS) return 0;
        WalkEffect *effect = &walk->effects[effects++];
        effect->source = (int32_t)pos;
        if (op->op == OP_ADD) {
            effect->amount = op->v;
            effect->transfer_steps = 0;
            base += (uint64_t)(op->v < 0 ? -(int64_t)op->v : op->v);
            continue;
        }
        if (op->op != OP_JZ || j + 6 >= count || op[1].op != OP_ADD || op[1].v != -1 ||
            op[2].op != OP_MOVE || op[3].op != OP_ADD || op[3].v != 1 ||
            op[4].op != OP_MOVE || (int64_t)op[4].v != -(int64_t)op[2].v ||
            op[5].op != OP_JNZ) return 0;
        int64_t dest = pos + op[2].v;
        if (dest < INT32_MIN || dest > INT32_MAX) return 0;
        if (dest < low) low = dest;
        if (dest > high) high = dest;
        effect->dest = (int32_t)dest;
        effect->transfer_steps = 3 + 2 * (uint64_t)(op[2].v < 0 ? -(int64_t)op[2].v : op[2].v);
        extra += 255 * effect->transfer_steps;
        ++base; /* internal opening bracket, even when the source is zero */
        j += 5;
    }
    if (!pos || !extra) return 0;
    walk->stride = (int32_t)pos;
    walk->low = (int32_t)low;
    walk->high = (int32_t)high;
    walk->count = effects;
    walk->base_steps = base;
    walk->max_steps = base + extra;
    return 1;
}

static uint64_t run_walk_loop(const WalkLoop *walk, unsigned char *mem,
                              size_t *offset, int64_t *address, int64_t amin,
                              int64_t amax, uint64_t budget)
{
    uint64_t cost = 1;
    while (mem[*offset] && budget - cost >= walk->max_steps &&
           *address + walk->low >= amin && *address + walk->high <= amax) {
        unsigned char *cell = mem + *offset;
        cost += walk->base_steps;
        for (unsigned j = 0; j < walk->count; ++j) {
            const WalkEffect *effect = &walk->effects[j];
            unsigned char *source = cell + effect->source;
            if (!effect->transfer_steps) {
                *source = (unsigned char)(*source + (unsigned)effect->amount);
            } else {
                unsigned char value = *source;
                cell[effect->dest] = (unsigned char)(cell[effect->dest] + value);
                *source = 0;
                cost += value * effect->transfer_steps;
            }
        }
        *address += walk->stride;
        if (walk->stride < 0) *offset -= (size_t)-(int64_t)walk->stride;
        else *offset += (size_t)walk->stride;
    }
    return cost;
}
