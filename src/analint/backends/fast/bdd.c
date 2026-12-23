/*
 * Reduced ordered BDDs with complemented edges. Even levels are current
 * state bits and the following odd levels are their next-state copies.
 * Each arena owns its unique table, operation cache, and resource limits.
 */
#ifdef __APPLE__
#define _DARWIN_C_SOURCE
#include <sys/mman.h>
#endif
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

typedef uint32_t Ref;
typedef struct { uint32_t level; Ref low, high; } Node;
typedef struct { Ref a, b, c, result; } Entry;
typedef struct {
    Ref relation;
    const uint8_t *writes;
    uint32_t top, width;
} Event;

typedef struct {
    Node *nodes;
    Ref *unique;
    Entry *cache;
    uint32_t count, capacity, buckets, cache_mask, limit, dimensions;
    uint32_t ticks;
    int exhausted;
    double deadline;
} Arena;

static _Thread_local Arena *arena;

#define nodes (arena->nodes)
#define unique (arena->unique)
#define cache (arena->cache)
#define count (arena->count)
#define capacity (arena->capacity)
#define buckets (arena->buckets)
#define cache_mask (arena->cache_mask)
#define limit (arena->limit)
#define dimensions (arena->dimensions)
#define exhausted (arena->exhausted)

static double monotonic(void)
{
    struct timespec stamp;
    clock_gettime(CLOCK_MONOTONIC, &stamp);
    return stamp.tv_sec + stamp.tv_nsec / 1e9;
}

enum { RESOURCE_LIMIT = 1, TIME_LIMIT = 2 };

static void resource_limit(void)
{
    if (!exhausted)
        exhausted = RESOURCE_LIMIT;
}

static int stopped(void)
{
    if (!exhausted && (++arena->ticks & 4095u) == 0 &&
        monotonic() >= arena->deadline)
        exhausted = TIME_LIMIT;
    return exhausted;
}

static uint64_t mix(uint64_t x)
{
    x ^= x >> 30;
    x *= UINT64_C(0xbf58476d1ce4e5b9);
    x ^= x >> 27;
    x *= UINT64_C(0x94d049bb133111eb);
    return x ^ (x >> 31);
}

static uint64_t hash(uint32_t a, uint32_t b, uint32_t c)
{
    return mix(a + UINT64_C(0x9e3779b97f4a7c15) * b +
               UINT64_C(0x517cc1b727220a95) * c);
}

/* On macOS, malloc can retain hundreds of MiB of freed tables across
 * successive arenas. Give large tables their own mapping so releasing
 * them also releases the pages. Keep small allocations on the heap. */
#ifdef __APPLE__
#define MAPPED_BYTES (1024u * 1024u)
#endif

static void *table_alloc(size_t bytes)
{
#ifdef __APPLE__
    if (bytes >= MAPPED_BYTES) {
        void *p = mmap(NULL, bytes, PROT_READ | PROT_WRITE,
                       MAP_PRIVATE | MAP_ANON, -1, 0);
        return p == MAP_FAILED ? NULL : p;
    }
#endif
    return calloc(1, bytes);
}

static void table_free(void *p, size_t bytes)
{
#ifdef __APPLE__
    if (bytes >= MAPPED_BYTES) {
        if (p)
            munmap(p, bytes);
        return;
    }
#else
    (void)bytes;
#endif
    free(p);
}

void bdd_free(Arena *owner)
{
    if (!owner)
        return;
    Arena *previous = arena;
    arena = owner;
    table_free(cache, (cache_mask + 1u) * sizeof(*cache));
    table_free(unique, buckets * sizeof(*unique));
    table_free(nodes, capacity * sizeof(*nodes));
    arena = previous == owner ? NULL : previous;
    free(owner);
}

Arena *bdd_init(uint32_t bits, uint32_t max_nodes, double seconds)
{
    if (bits > 1024 || max_nodes < 4096 || max_nodes > 12000000 ||
        !(seconds > 0 && seconds <= 10))
        return NULL;
    Arena *owner = calloc(1, sizeof(*owner));
    if (!owner)
        return NULL;
    arena = owner;
    owner->deadline = monotonic() + seconds;
    dimensions = bits;
    limit = max_nodes;
    exhausted = 0;
    capacity = 4096;
    buckets = 2 * capacity;
    uint32_t cache_size = 4096;
    while (cache_size < max_nodes / 2 && cache_size < (1u << 20))
        cache_size *= 2;
    cache_mask = cache_size - 1;
    count = 1;
    nodes = table_alloc(capacity * sizeof(*nodes));
    unique = table_alloc(buckets * sizeof(*unique));
    cache = table_alloc(cache_size * sizeof(*cache));
    if (!nodes || !unique || !cache) {
        bdd_free(owner);
        return NULL;
    }
    nodes[0] = (Node){UINT32_MAX, 0, 0};
    return owner;
}

void bdd_use(Arena *owner, double seconds)
{
    arena = owner;
    if (!(seconds > 0 && seconds <= 10)) {
        resource_limit();
        return;
    }
    arena->deadline = monotonic() + seconds;
}

int bdd_exhausted(int poll_deadline)
{
    if (poll_deadline && !exhausted && monotonic() >= arena->deadline)
        exhausted = TIME_LIMIT;
    return exhausted;
}

static Node *grow_nodes(size_t bytes)
{
#ifdef __APPLE__
    if (bytes >= MAPPED_BYTES) {
        Node *expanded = table_alloc(bytes);
        if (expanded) {
            memcpy(expanded, nodes, count * sizeof(*nodes));
            table_free(nodes, capacity * sizeof(*nodes));
        }
        return expanded;
    }
#endif
    return realloc(nodes, bytes);
}

static int grow(void)
{
    uint32_t new_capacity = capacity * 2;
    if (new_capacity > limit)
        new_capacity = limit;
    if (new_capacity == capacity)
        return 0;
    Ref *table = table_alloc(2 * buckets * sizeof(*table));
    if (!table)
        return 0;
    Node *expanded = grow_nodes(new_capacity * sizeof(*nodes));
    if (!expanded) {
        table_free(table, 2 * buckets * sizeof(*table));
        return 0;
    }
    nodes = expanded;
    table_free(unique, buckets * sizeof(*unique));
    unique = table;
    buckets *= 2;
    capacity = new_capacity;
    for (Ref i = 1; i < count; ++i) {
        if (stopped())
            return 0;
        Node node = nodes[i];
        uint32_t slot = hash(node.level, node.low, node.high) & (buckets - 1);
        while (unique[slot])
            slot = (slot + 1) & (buckets - 1);
        unique[slot] = i;
    }
    return 1;
}

static uint32_t level(Ref ref) { return nodes[ref >> 1].level; }

static Ref child(Ref ref, uint32_t at, int branch)
{
    Node node = nodes[ref >> 1];
    if (node.level != at)
        return ref;
    return (branch ? node.high : node.low) ^ (ref & 1);
}

static Ref make(uint32_t at, Ref low, Ref high)
{
    if (low == high || stopped())
        return low;
    Ref sign = low & 1;
    low ^= sign;
    high ^= sign;
    uint32_t slot = hash(at, low, high) & (buckets - 1);
    while (unique[slot]) {
        Ref i = unique[slot];
        Node node = nodes[i];
        if (at == node.level && low == node.low && high == node.high)
            return (i << 1) | sign;
        slot = (slot + 1) & (buckets - 1);
    }
    if (count == capacity) {
        if (!grow()) {
            resource_limit();
            return 0;
        }
        slot = hash(at, low, high) & (buckets - 1);
        while (unique[slot])
            slot = (slot + 1) & (buckets - 1);
    }
    Ref index = count++;
    nodes[index] = (Node){at, low, high};
    unique[slot] = index;
    return (index << 1) | sign;
}

static int valid(Ref ref)
{
    return (ref >> 1) < count &&
           (ref < 2 || level(ref) != UINT32_MAX);
}

Ref bdd_var(uint32_t at)
{
    if (at >= 2 * dimensions) {
        resource_limit();
        return 0;
    }
    return make(at, 0, 1);
}

static uint32_t minimum(uint32_t a, uint32_t b) { return a < b ? a : b; }

static Ref ite(Ref a, Ref b, Ref c)
{
    if (stopped() || !a || b == c)
        return c;
    if (a == 1)
        return b;
    if (b == 1 && c == 0)
        return a;
    if (b == 0 && c == 1)
        return a ^ 1;
    if (a & 1) {
        a ^= 1;
        Ref swap = b;
        b = c;
        c = swap;
    }
    Ref sign = c & 1;
    b ^= sign;
    c ^= sign;
    Entry *entry = &cache[hash(a, b, c) & cache_mask];
    if (entry->a == a && entry->b == b && entry->c == c)
        return entry->result ^ sign;
    uint32_t at = minimum(level(a), minimum(level(b), level(c)));
    Ref low = ite(child(a, at, 0), child(b, at, 0), child(c, at, 0));
    Ref high = ite(child(a, at, 1), child(b, at, 1), child(c, at, 1));
    Ref result = make(at, low, high);
    *entry = (Entry){a, b, c, result};
    return result ^ sign;
}

Ref bdd_ite(Ref a, Ref b, Ref c)
{
    if (!valid(a) || !valid(b) || !valid(c)) {
        resource_limit();
        return 0;
    }
    return ite(a, b, c);
}

static Ref meet(Ref a, Ref b)
{
    if (b < a) {
        Ref swap = a;
        a = b;
        b = swap;
    }
    if (a == 0 || a == (b ^ 1))
        return 0;
    if (a == 1 || a == b)
        return b;
    if (stopped())
        return 0;
    const uint32_t key = 0x40000000u;
    Entry *entry = &cache[hash(a, b, key) & cache_mask];
    if (entry->a == a && entry->b == b && entry->c == key)
        return entry->result;
    uint32_t at = minimum(level(a), level(b));
    Ref low = meet(child(a, at, 0), child(b, at, 0));
    Ref high = meet(child(a, at, 1), child(b, at, 1));
    Ref result = make(at, low, high);
    *entry = (Entry){a, b, key, result};
    return result;
}

Ref bdd_and(Ref a, Ref b)
{
    if (!valid(a) || !valid(b)) {
        resource_limit();
        return 0;
    }
    return meet(a, b);
}

/* Test for a common assignment without interning the intersection. */
static int intersects(Ref a, Ref b)
{
    if (b < a) {
        Ref swap = a;
        a = b;
        b = swap;
    }
    if (a == 0 || a == (b ^ 1) || stopped())
        return 0;
    if (a == 1 || a == b)
        return 1;
    const uint32_t key = 0x50000000u;
    Entry *entry = &cache[hash(a, b, key) & cache_mask];
    if (entry->a == a && entry->b == b && entry->c == key)
        return entry->result;
    uint32_t at = minimum(level(a), level(b));
    int result = intersects(child(a, at, 0), child(b, at, 0)) ||
                 intersects(child(a, at, 1), child(b, at, 1));
    *entry = (Entry){a, b, key, result};
    return result;
}

int bdd_intersects(Ref a, Ref b)
{
    if (!valid(a) || !valid(b)) {
        resource_limit();
        return 0;
    }
    return intersects(a, b);
}

static Ref join(Ref a, Ref b) { return meet(a ^ 1, b ^ 1) ^ 1; }

/* Import a function from another live arena. Each importer id names one
 * source arena and one level map for the lifetime of the destination arena. */
static Ref import_ref(const Node *source, Ref ref, const uint32_t *levels, uint32_t key)
{
    if (ref < 2 || stopped())
        return ref & 1;
    Ref index = ref >> 1;
    Entry *entry = &cache[hash(index, 0, key) & cache_mask];
    if (entry->a == index && entry->b == 0 && entry->c == key)
        return entry->result ^ (ref & 1);
    Node node = source[index];
    uint32_t at = levels[node.level / 2];
    if (at >= dimensions) {
        resource_limit();
        return 0;
    }
    at = 2 * at + (node.level & 1);
    Ref low = import_ref(source, node.low, levels, key);
    Ref high = import_ref(source, node.high, levels, key);
    /* A differently ordered slice can move a child before its parent. */
    Ref result = at < minimum(level(low), level(high))
        ? make(at, low, high) : ite(make(at, 0, 1), high, low);
    *entry = (Entry){index, 0, key, result};
    return result ^ (ref & 1);
}

/*
 * Fused image, abstraction and renaming. Unwritten bits retain their names,
 * and are never quantified. For a preimage, set's written levels are read as
 * next-state levels; for an image, surviving next levels become current.
 */
static Ref product(Ref set, Ref relation, const uint8_t *writes,
                   uint32_t id, int backward)
{
    if (stopped() || !set || !relation)
        return 0;
    if (set == 1 && relation == 1)
        return 1;
    uint32_t sl = level(set);
    uint32_t rl = level(relation);
    uint32_t adjusted = sl + (sl != UINT32_MAX && backward && writes[sl / 2]);
    uint32_t at = minimum(adjusted, rl);
    Entry *entry = &cache[hash(set, relation, id) & cache_mask];
    if (entry->a == set && entry->b == relation && entry->c == id)
        return entry->result;
    Ref low = product(adjusted == at ? child(set, sl, 0) : set,
                      child(relation, at, 0), writes, id, backward);
    Ref high = product(adjusted == at ? child(set, sl, 1) : set,
                       child(relation, at, 1), writes, id, backward);
    Ref result;
    if (writes[at / 2] && (int)(at % 2) == backward)
        result = join(low, high);
    else
        result = make(at & ~1u, low, high);
    *entry = (Entry){set, relation, id, result};
    return result;
}

static Ref fire(Ref set, const Event *events, uint32_t i, int backward)
{
    return product(set, events[i].relation, events[i].writes,
                   0x80000000u | (2 * i + backward), backward);
}

static Ref saturate(Ref set, Ref allowed, uint32_t bit, const Event *events,
                    const uint32_t *offset, int backward)
{
    if (stopped() || !set || set == allowed || bit == dimensions)
        return set;
    uint32_t key = 0xc0000000u | bit;
    Entry *entry = &cache[hash(set, allowed, key) & cache_mask];
    if (entry->a == set && entry->b == allowed && entry->c == key)
        return entry->result;
    Ref before, result = set;
    uint32_t at = 2 * bit;
    Ref allow_low = child(allowed, at, 0);
    Ref allow_high = child(allowed, at, 1);
    uint32_t first = offset[bit], end = offset[bit + 1];
    Ref processed[end - first + 1];
    memset(processed, 0, (end - first) * sizeof(*processed));
    do {
        Ref low = saturate(child(result, at, 0), allow_low, bit + 1,
                           events, offset, backward);
        Ref high = saturate(child(result, at, 1), allow_high, bit + 1,
                            events, offset, backward);
        result = make(at, low, high);
        before = result;
        for (uint32_t i = first; i < end; ++i) {
            Ref delta = meet(result, processed[i - first] ^ 1);
            processed[i - first] = result;
            Ref next = fire(delta, events, i, backward);
            result = join(result, meet(next, allowed));
        }
    } while (!exhausted && before != result && result != allowed);
    /* A fixed point is unchanged when another event revisits this suffix. */
    if (result != set) {
        Entry *closed = &cache[hash(result, allowed, key) & cache_mask];
        *closed = (Entry){result, allowed, key, result};
    }
    *entry = (Entry){set, allowed, key, result};
    return result;
}

static int valid_event(Event event)
{
    return valid(event.relation) && event.writes && event.width == dimensions &&
           event.top < dimensions;
}

Ref bdd_close(Ref set, Ref allowed, const Event *events, uint32_t length, int backward)
{
    if (!valid(set) || !valid(allowed) || length > 10000 ||
        (length && !events) ||
        (backward != 0 && backward != 1)) {
        resource_limit();
        return 0;
    }
    if (!length)
        return set;
    for (uint32_t i = 0; i < length; ++i) {
        if (!valid_event(events[i]) || (i && events[i].top < events[i - 1].top)) {
            resource_limit();
            return 0;
        }
    }
    memset(cache, 0, (cache_mask + 1) * sizeof(*cache));
    uint32_t offset[1025];
    uint32_t i = 0;
    for (uint32_t bit = 0; bit <= dimensions; ++bit) {
        offset[bit] = i;
        while (i < length && events[i].top == bit)
            ++i;
    }
    return saturate(set, allowed, 0, events, offset, backward);
}

Ref bdd_image(Ref set, const Event *events, uint32_t length,
              uint32_t first, uint32_t end, int backward)
{
    if (!valid(set) || first > end || end > length || length > 10000 ||
        (length && !events) ||
        (backward != 0 && backward != 1)) {
        resource_limit();
        return 0;
    }
    Ref result = 0;
    for (uint32_t i = first; i < end && !stopped(); ++i) {
        if (!valid_event(events[i])) {
            resource_limit();
            return 0;
        }
        result = join(result, fire(set, events, i, backward));
    }
    return result;
}

void bdd_clear(void)
{
    memset(cache, 0, (cache_mask + 1) * sizeof(*cache));
}

static double power2(double value, uint32_t exponent)
{
    while (value && exponent--)
        value *= 2;
    return value;
}

static double cardinality(Ref set, uint32_t from, double *counts)
{
    if (stopped())
        return 0;
    if (set < 2)
        return power2(set, dimensions - from);
    uint32_t at = level(set) / 2;
    /* Every reduced nonterminal has a satisfying assignment, so zero
     * denotes an unvisited entry in the zero-filled scratch table. */
    if (!counts[set])
        counts[set] = cardinality(child(set, 2 * at, 0), at + 1, counts) +
                      cardinality(child(set, 2 * at, 1), at + 1, counts);
    return power2(counts[set], at - from);
}

double bdd_cardinality(Ref set)
{
    if (!valid(set)) {
        resource_limit();
        return 0;
    }
    /* Children were interned before their parents. Include both signs
     * of the root, but no nodes created later in the same arena. */
    size_t bytes = ((set | 1u) + 1u) * sizeof(double);
    double *counts = table_alloc(bytes);
    if (!counts) {
        resource_limit();
        return 0;
    }
    double result = cardinality(set, 0, counts);
    table_free(counts, bytes);
    return result;
}

void bdd_decompose(Ref set, uint32_t *record, uint32_t size)
{
    if (!valid(set) || set < 2 || !record || size != 3) {
        resource_limit();
        return;
    }
    uint32_t at = level(set);
    record[0] = at / 2;
    record[1] = child(set, at, 0);
    record[2] = child(set, at, 1);
}

/* Return occupied levels, including written variables missing from relation. */
void bdd_support(Ref set, uint8_t *result, uint32_t width)
{
    if (!valid(set) || !result || width != dimensions) {
        resource_limit();
        return;
    }
    uint8_t *seen = calloc(count, sizeof(*seen));
    if (!seen) {
        resource_limit();
        return;
    }
    Ref *stack = malloc(2 * count * sizeof(*stack));
    if (!stack) {
        free(seen);
        resource_limit();
        return;
    }
    uint32_t size = 0;
    stack[size++] = set >> 1;
    while (size && !stopped()) {
        Ref index = stack[--size];
        if (!index || seen[index])
            continue;
        seen[index] = 1;
        Node node = nodes[index];
        result[node.level / 2] = 1;
        stack[size++] = node.low >> 1;
        stack[size++] = node.high >> 1;
    }
    free(stack);
    free(seen);
}

static Ref project(Ref set, const uint8_t *drop)
{
    if (set < 2 || stopped())
        return set;
    uint32_t key = 0xd0000000u;
    Entry *entry = &cache[hash(set, 0, key) & cache_mask];
    if (entry->a == set && entry->b == 0 && entry->c == key)
        return entry->result;
    uint32_t at = level(set);
    Ref low = project(child(set, at, 0), drop);
    Ref high = project(child(set, at, 1), drop);
    Ref result = drop[at / 2] ? join(low, high) : make(at, low, high);
    *entry = (Entry){set, 0, key, result};
    return result;
}

Ref bdd_project(Ref set, const uint8_t *drop, uint32_t size)
{
    if (!valid(set) || !drop || size != dimensions) {
        resource_limit();
        return 0;
    }
    memset(cache, 0, (cache_mask + 1) * sizeof(*cache));
    return project(set, drop);
}

int bdd_pick(Ref set, uint8_t *bits, uint32_t size)
{
    if (!valid(set) || !set || !bits || size != dimensions)
        return 0;
    memset(bits, 0, dimensions);
    while (set > 1 && !stopped()) {
        uint32_t at = level(set);
        if (at % 2)
            return 0;
        Ref low = child(set, at, 0);
        bits[at / 2] = low == 0;
        set = low ? low : child(set, at, 1);
    }
    return set == 1;
}

#undef capacity
#undef buckets
#undef cache_mask
#undef nodes
#undef count

void bdd_import(const Arena *source, const uint32_t *levels, uint32_t importer,
                Ref *refs, uint32_t length)
{
    if (!source || source == arena || !levels || importer >= 0x10000000u || !refs) {
        resource_limit();
        return;
    }
    for (uint32_t i = 0; i < length && !stopped(); ++i) {
        if ((refs[i] >> 1) >= source->count) {
            resource_limit();
            return;
        }
        refs[i] = import_ref(source->nodes, refs[i], levels, 0xe0000000u | importer);
    }
}

size_t bdd_memory(const Arena *owner)
{
    return sizeof(*owner) + (size_t)owner->capacity * sizeof(Node) +
           (size_t)owner->buckets * sizeof(Ref) +
           (owner->cache_mask + 1u) * sizeof(Entry);
}
