#include "runtime.h"

#ifdef LAMBDA_ATOMIC_RC
static void arena_lock(AdtArena *a) {
    while (__atomic_exchange_n(&a->arena_lock, 1, __ATOMIC_ACQUIRE)) {
        while (__atomic_load_n(&a->arena_lock, __ATOMIC_RELAXED)) {
        }
    }
}
static void arena_unlock(AdtArena *a) {
    __atomic_store_n(&a->arena_lock, 0, __ATOMIC_RELEASE);
}
#else
static void arena_lock(AdtArena *a) { (void)a; }
static void arena_unlock(AdtArena *a) { (void)a; }
#endif

#define LAMBDA_ARENA_INITIAL_ROWS 1024
#define LAMBDA_ARENA_INITIAL_EDGES 1024
#define LAMBDA_ARENA_FRAME_LIMIT_DEFAULT 4096
#define LAMBDA_ARENA_RC_IMMORTAL (-1)
#define LAMBDA_ARENA_RC_FREED    (-2)

int64_t lambda_arena_row_limit = 0;

#ifdef LAMBDA_ATOMIC_RC
static void arena_retire(uint64_t ***list, int64_t *count, int64_t *cap,
                         uint64_t *old) {
    if (!old) return;
    if (*count == *cap) {
        int64_t ncap = *cap ? *cap * 2 : 4;
        if ((uint64_t)ncap > (uint64_t)SIZE_MAX / sizeof(uint64_t *))
            fail("out of memory growing the ADT arena retired list");
        uint64_t **grown = (uint64_t **)realloc(
            *list, (size_t)ncap * sizeof(uint64_t *));
        if (!grown) fail("out of memory growing the ADT arena retired list");
        *list = grown;
        *cap = ncap;
    }
    (*list)[(*count)++] = old;
}
#endif

static int64_t arena_row_limit(void) {
    static int initialized = 0;
    static int64_t limit = 0;
    if (initialized) return limit;
    initialized = 1;
    const char *raw = getenv("LAMBDA_ARENA_MAX_ROWS");
    if (!raw || !*raw) return limit;
    char *end = NULL;
    long long parsed = strtoll(raw, &end, 10);
    if (end == raw || (end && *end != '\0') || parsed < 0) {
        fail("LAMBDA_ARENA_MAX_ROWS must be a non-negative integer");
    }
    limit = (int64_t)parsed;
    return limit;
}

static int64_t arena_frame_limit(void) {
    static int initialized = 0;
    static int64_t limit = LAMBDA_ARENA_FRAME_LIMIT_DEFAULT;
    if (initialized) return limit;
    initialized = 1;
    const char *raw = getenv("LAMBDA_ARENA_FRAME_LIMIT");
    if (!raw || !*raw) return limit;
    char *end = NULL;
    long long parsed = strtoll(raw, &end, 10);
    if (end == raw || (end && *end != '\0') || parsed < 0) {
        fail("LAMBDA_ARENA_FRAME_LIMIT must be a non-negative integer");
    }
    limit = (int64_t)parsed;
    return limit;
}

AdtArena *lambda_arena_new(int64_t width) {
    if (width < 0 || width > 64) fail("ADT arena width out of range");
    lambda_arena_row_limit = arena_row_limit();
    AdtArena *a = (AdtArena *)xmalloc(sizeof(AdtArena));
    memset(a, 0, sizeof(AdtArena));
    a->cap = LAMBDA_ARENA_INITIAL_ROWS;
    if (lambda_arena_row_limit > 0 && lambda_arena_row_limit < a->cap)
        a->cap = lambda_arena_row_limit;
    a->width = width;
    a->words = (uint64_t *)xmalloc((size_t)a->cap * (size_t)(width + 1) * sizeof(uint64_t));
    a->rcs = (int64_t *)xmalloc((size_t)a->cap * sizeof(int64_t));
    memset(a->rcs, 0, (size_t)a->cap * sizeof(int64_t));
    a->edge_cap = LAMBDA_ARENA_INITIAL_EDGES;
    a->edges = (uint64_t *)xmalloc((size_t)a->edge_cap * sizeof(uint64_t));
    a->free_head = -1;
    a->frame_limit = arena_frame_limit();
    return a;
}

static void arena_resize(AdtArena *a, int64_t cap) {
    if (cap <= a->cap || cap > INT64_MAX / 2) fail("invalid ADT arena resize");
    size_t row_words = (size_t)(a->width + 1);
    if ((uint64_t)cap > (uint64_t)SIZE_MAX / (row_words * sizeof(uint64_t)))
        fail("out of memory growing ADT arena");
#ifdef LAMBDA_ATOMIC_RC
    uint64_t *fresh_words = (uint64_t *)xmalloc(
        (size_t)cap * row_words * sizeof(uint64_t));
    memcpy(fresh_words, a->words,
           (size_t)a->cap * row_words * sizeof(uint64_t));
    arena_retire(&a->retired_words, &a->retired_words_count,
                 &a->retired_words_cap, a->words);
    a->words = fresh_words;
#else
    uint64_t *words = (uint64_t *)realloc(
        a->words, (size_t)cap * row_words * sizeof(uint64_t));
    if (!words) fail("out of memory growing ADT arena");
    a->words = words;
#endif
    if ((uint64_t)cap > (uint64_t)SIZE_MAX / sizeof(int64_t))
        fail("out of memory growing ADT arena refcounts");
    int64_t *rcs = (int64_t *)xmalloc((size_t)cap * sizeof(int64_t));
    memcpy(rcs, a->rcs, (size_t)a->cap * sizeof(int64_t));
    memset(rcs + a->cap, 0, (size_t)(cap - a->cap) * sizeof(int64_t));
    free(a->rcs);
    a->rcs = rcs;
    a->cap = cap;
}

static void arena_grow(AdtArena *a) {
    if (a->cap > INT64_MAX / 2) fail("ADT arena is too large");
    arena_resize(a, a->cap * 2);
}

static int64_t arena_reserve_locked(AdtArena *a, int64_t tag) {
    int64_t limit = arena_row_limit();
    if (a->free_head >= 0) {
        int64_t id = a->free_head;
        uint64_t *row = a->words + (size_t)id * (size_t)(a->width + 1);
        a->free_head = (int64_t)row[0];
        a->free_count--;
        a->rcs[id] = 1;
        row[0] = (uint64_t)tag;
        a->alloc_count++;
        a->reuse_count++;
        return id;
    }
    int64_t id;
    if (limit > 0 && a->count >= limit) {
        arena_unlock(a);
        fail("ADT arena row limit exceeded (LAMBDA_ARENA_MAX_ROWS); "
             "the live data set did not fit in the configured cap");
    }
    if (a->count >= a->cap) {
        if (limit > 0) {
            int64_t target = a->cap * 2;
            if (target > limit) target = limit;
            if (target <= a->cap) {
                arena_unlock(a);
                fail("ADT arena row limit exceeded (LAMBDA_ARENA_MAX_ROWS)");
            }
            arena_resize(a, target);
        } else {
            arena_grow(a);
        }
    }
    id = a->count++;
    uint64_t *row = a->words + (size_t)id * (size_t)(a->width + 1);
    row[0] = (uint64_t)tag;
    a->rcs[id] = 1;
    a->alloc_count++;
    a->fresh_count++;
    if (a->count > a->peak_count) a->peak_count = a->count;
    return id;
}

int64_t lambda_arena_alloc(AdtArena *a, int64_t tag) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    int64_t id = arena_reserve_locked(a, tag);
    arena_unlock(a);
    return id;
}

static int64_t arena_alloc_fields(AdtArena *a, int64_t tag,
                                  int count, const uint64_t *vals) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    int64_t id = arena_reserve_locked(a, tag);
    uint64_t *row = a->words + (size_t)id * (size_t)(a->width + 1);
    for (int i = 0; i < count; i++) row[i + 1] = vals[i];
    arena_unlock(a);
    return id;
}

void lambda_arena_retain(AdtArena *a, int64_t id) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    if (id < 0 || id >= a->count) {
        arena_unlock(a);
        fail("ADT arena retain out of bounds");
    }
    if (a->rcs[id] == LAMBDA_ARENA_RC_IMMORTAL) {
        arena_unlock(a);
        return;
    }
    if (a->rcs[id] <= 0) {
        arena_unlock(a);
        fail("ADT arena row retained after it was freed");
    }
    a->rcs[id]++;
    arena_unlock(a);
}

void lambda_arena_make_immortal(AdtArena *a, int64_t id) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    if (id < 0 || id >= a->count) {
        arena_unlock(a);
        fail("ADT arena immortal id out of bounds");
    }
    if (a->rcs[id] == 0 || a->rcs[id] == LAMBDA_ARENA_RC_FREED) {
        arena_unlock(a);
        fail("ADT arena row made immortal after it was freed");
    }
    a->rcs[id] = LAMBDA_ARENA_RC_IMMORTAL;
    arena_unlock(a);
}

int64_t lambda_arena_dec(AdtArena *a, int64_t id) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    if (id < 0 || id >= a->count) {
        arena_unlock(a);
        fail("ADT arena release out of bounds");
    }
    if (a->rcs[id] == LAMBDA_ARENA_RC_IMMORTAL) {
        arena_unlock(a);
        return 0;
    }
    if (a->rcs[id] <= 0) {
        arena_unlock(a);
        fail("ADT arena row released after it was freed");
    }
    a->rcs[id]--;
    int64_t zero = a->rcs[id] == 0;
    arena_unlock(a);
    return zero;
}

void lambda_arena_reclaim(AdtArena *a, int64_t id) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    if (id < 0 || id >= a->count) {
        arena_unlock(a);
        fail("ADT arena reclaim out of bounds");
    }
    if (a->rcs[id] == LAMBDA_ARENA_RC_FREED) {
        arena_unlock(a);
        fail("ADT arena row reclaimed after it was already freed");
    }
    if (a->rcs[id] == LAMBDA_ARENA_RC_IMMORTAL) {
        arena_unlock(a);
        fail("ADT arena immortal row cannot be reclaimed");
    }
    if (a->rcs[id] > 0) {
        arena_unlock(a);
        fail("ADT arena row reclaimed while still live");
    }
    int64_t row_bytes = (a->width + 2) * (int64_t)sizeof(uint64_t);
    a->reclaim_count++;
    if (a->frame_limit > 0 && row_bytes > a->frame_limit) {
        a->dropped_rows++;
    } else {
        uint64_t *row = a->words + (size_t)id * (size_t)(a->width + 1);
        row[0] = (uint64_t)a->free_head;
        a->free_head = id;
        a->free_count++;
    }
    a->rcs[id] = LAMBDA_ARENA_RC_FREED;
    arena_unlock(a);
}

int64_t lambda_arena_mark(AdtArena *a) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    int64_t count = a->count;
    arena_unlock(a);
    return count;
}

int64_t lambda_arena_mark_edges(AdtArena *a) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    int64_t count = a->edge_count;
    arena_unlock(a);
    return count;
}

void lambda_arena_reset(AdtArena *a, int64_t rows, int64_t edges) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    if (rows < 0 || rows > a->count || edges < 0 || edges > a->edge_count) {
        arena_unlock(a);
        fail("invalid ADT arena reset mark");
    }
    if (a->count > a->peak_count) a->peak_count = a->count;
    if (a->free_head >= 0) {
        int64_t kept_head = -1;
        int64_t kept = 0;
        int64_t id = a->free_head;
        while (id >= 0) {
            uint64_t *row = a->words + (size_t)id * (size_t)(a->width + 1);
            int64_t next = (int64_t)row[0];
            if (id < rows) {
                row[0] = (uint64_t)kept_head;
                kept_head = id;
                kept++;
            }
            id = next;
        }
        a->free_head = kept_head;
        a->free_count = kept;
    }
    a->count = rows;
    a->edge_count = edges;
    arena_unlock(a);
}

int64_t lambda_arena_alloc1(AdtArena *a, int64_t tag, uint64_t v0) {
    uint64_t vals[1] = { v0 };
    return arena_alloc_fields(a, tag, 1, vals);
}
int64_t lambda_arena_alloc2(AdtArena *a, int64_t tag, uint64_t v0, uint64_t v1) {
    uint64_t vals[2] = { v0, v1 };
    return arena_alloc_fields(a, tag, 2, vals);
}
int64_t lambda_arena_alloc3(AdtArena *a, int64_t tag, uint64_t v0, uint64_t v1, uint64_t v2) {
    uint64_t vals[3] = { v0, v1, v2 };
    return arena_alloc_fields(a, tag, 3, vals);
}
int64_t lambda_arena_alloc4(AdtArena *a, int64_t tag, uint64_t v0, uint64_t v1, uint64_t v2, uint64_t v3) {
    uint64_t vals[4] = { v0, v1, v2, v3 };
    return arena_alloc_fields(a, tag, 4, vals);
}

void lambda_arena_set(AdtArena *a, int64_t id, int64_t slot, uint64_t value) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    if (id < 0 || id >= a->count || slot < 0 || slot >= a->width) {
        arena_unlock(a);
        fail("ADT arena set out of bounds");
    }
    if (a->rcs[id] == LAMBDA_ARENA_RC_FREED) {
        arena_unlock(a);
        fail("ADT arena set on freed row");
    }
    a->words[(size_t)id * (size_t)(a->width + 1) + (size_t)slot + 1] = value;
    arena_unlock(a);
}

uint64_t lambda_arena_get(AdtArena *a, int64_t id, int64_t slot) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    if (id < 0 || id >= a->count || slot < 0 || slot >= a->width) {
        arena_unlock(a);
        fail("ADT arena get out of bounds");
    }
    if (a->rcs[id] == LAMBDA_ARENA_RC_FREED) {
        arena_unlock(a);
        fail("ADT arena get on freed row");
    }
    uint64_t value = a->words[(size_t)id * (size_t)(a->width + 1) + (size_t)slot + 1];
    arena_unlock(a);
    return value;
}

uint64_t *lambda_arena_row(AdtArena *a, int64_t id) {
    if (!a || id < 0 || id >= a->count) fail("ADT arena row out of bounds");
    return a->words + (size_t)id * (size_t)(a->width + 1) + 1;
}

int64_t lambda_arena_tag(AdtArena *a, int64_t id) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    if (id < 0 || id >= a->count) {
        arena_unlock(a);
        fail("ADT arena tag out of bounds");
    }
    if (a->rcs[id] == LAMBDA_ARENA_RC_FREED) {
        arena_unlock(a);
        fail("ADT arena tag on freed row");
    }
    int64_t tag = (int64_t)a->words[(size_t)id * (size_t)(a->width + 1)];
    arena_unlock(a);
    return tag;
}

typedef void (*ArenaFreeStep)(AdtArena *, int64_t);

typedef struct ArenaDropItem {
    AdtArena *arena;
    ArenaFreeStep step;
    int64_t id;
} ArenaDropItem;

typedef struct ArenaDropWork {
    ArenaDropItem *items;
    size_t count;
    size_t cap;
    int busy;
} ArenaDropWork;

#ifdef LAMBDA_ATOMIC_RC
#ifdef _WIN32
static ArenaDropWork *arena_drop_work_slot(void) {
    static volatile LONG key = -1;
    if (key == -1) {
        DWORD fresh = TlsAlloc();
        if (fresh == TLS_OUT_OF_INDEXES) fail("out of memory: arena TLS slot");
        if (InterlockedCompareExchange(&key, (LONG)fresh, -1) != -1) {
            TlsFree(fresh);
        }
    }
    ArenaDropWork *w = (ArenaDropWork *)TlsGetValue((DWORD)key);
    if (!w) {
        w = (ArenaDropWork *)calloc(1, sizeof(ArenaDropWork));
        if (!w) fail("out of memory: arena drop worklist");
        TlsSetValue((DWORD)key, w);
    }
    return w;
}
#else
static pthread_key_t arena_drop_work_key;
static pthread_once_t arena_drop_work_once = PTHREAD_ONCE_INIT;
static void arena_drop_work_destroy(void *raw) {
    ArenaDropWork *w = (ArenaDropWork *)raw;
    if (!w) return;
    free(w->items);
    free(w);
}
static void arena_drop_work_make(void) {
    if (pthread_key_create(&arena_drop_work_key, arena_drop_work_destroy) != 0)
        fail("out of memory: arena drop worklist key");
}
static ArenaDropWork *arena_drop_work_slot(void) {
    pthread_once(&arena_drop_work_once, arena_drop_work_make);
    ArenaDropWork *w = (ArenaDropWork *)pthread_getspecific(arena_drop_work_key);
    if (!w) {
        w = (ArenaDropWork *)calloc(1, sizeof(ArenaDropWork));
        if (!w) fail("out of memory: arena drop worklist");
        pthread_setspecific(arena_drop_work_key, w);
    }
    return w;
}
#endif
#else
static ArenaDropWork g_arena_drop_work;
static ArenaDropWork *arena_drop_work_slot(void) {
    return &g_arena_drop_work;
}
#endif

static void arena_drop_push(AdtArena *a, ArenaFreeStep step, int64_t id) {
    ArenaDropWork *w = arena_drop_work_slot();
    if (w->count == w->cap) {
        size_t cap = w->cap ? w->cap * 2 : 32;
        ArenaDropItem *items = (ArenaDropItem *)realloc(
            w->items, cap * sizeof(ArenaDropItem));
        if (!items) fail("out of memory growing the arena drop worklist");
        w->items = items;
        w->cap = cap;
    }
    w->items[w->count].arena = a;
    w->items[w->count].step = step;
    w->items[w->count].id = id;
    w->count++;
}

void lambda_arena_enqueue_drop(AdtArena *a, void *step_raw, int64_t id) {
    if (!a) fail("null ADT arena");
    if (!step_raw) fail("null ADT arena drop step");
    arena_drop_push(a, (ArenaFreeStep)step_raw, id);
}

void lambda_arena_drop(AdtArena *a, void *step_raw, int64_t id) {
    if (!a) return;
    if (!step_raw) fail("null ADT arena drop step");
    ArenaFreeStep step = (ArenaFreeStep)step_raw;
    ArenaDropWork *w = arena_drop_work_slot();
    if (w->busy) {
        arena_drop_push(a, step, id);
        return;
    }
    w->busy = 1;
    arena_drop_push(a, step, id);
    while (w->count) {
        ArenaDropItem item = w->items[--w->count];
        item.step(item.arena, item.id);
    }
    w->busy = 0;
}

static void arena_edge_grow(AdtArena *a) {
    if (a->edge_cap > INT64_MAX / 2) fail("ADT edge arena is too large");
    int64_t cap = a->edge_cap * 2;
    if ((uint64_t)cap > (uint64_t)SIZE_MAX / sizeof(uint64_t))
        fail("out of memory growing ADT edge arena");
#ifdef LAMBDA_ATOMIC_RC
    uint64_t *fresh = (uint64_t *)xmalloc((size_t)cap * sizeof(uint64_t));
    memcpy(fresh, a->edges, (size_t)a->edge_cap * sizeof(uint64_t));
    arena_retire(&a->retired_edges, &a->retired_edges_count,
                 &a->retired_edges_cap, a->edges);
    a->edges = fresh;
#else
    uint64_t *edges = (uint64_t *)realloc(a->edges, (size_t)cap * sizeof(uint64_t));
    if (!edges) fail("out of memory growing ADT edge arena");
    a->edges = edges;
#endif
    a->edge_cap = cap;
}

int64_t lambda_arena_attach_list(AdtArena *a, Value *list) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    int64_t count = 0;
    Value *cur = list;
    while (cur && cur->tag == TAG_CONS) {
        count++;
        cur = (Value *)cur->p;
    }
    if (cur && cur->tag != TAG_NIL) {
        arena_unlock(a);
        fail("ADT child list is not a proper list");
    }
    if (a->edge_count + count + 1 > a->edge_cap) {
        while (a->edge_count + count + 1 > a->edge_cap) arena_edge_grow(a);
    }
    int64_t start = a->edge_count;
    a->edges[start] = (uint64_t)count;
    a->edge_count += count + 1;
    cur = list;
    for (int64_t i = 0; i < count; i++) {
        if (!cur || cur->tag != TAG_CONS) {
            arena_unlock(a);
            fail("ADT child list changed during attach");
        }
        Value *head = (Value *)(intptr_t)cur->i;
        Value *tail = (Value *)cur->p;
        a->edges[start + 1 + i] = (uint64_t)lambda_get_int(head);
        cur = tail;
    }
    arena_unlock(a);
    lambda_release(list);
    return start;
}

Value *lambda_arena_get_list(AdtArena *a, int64_t start) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    if (start < 0 || start >= a->edge_count) {
        arena_unlock(a);
        fail("ADT child list out of bounds");
    }
    int64_t count = (int64_t)a->edges[start];
    Value *out = lambda_nil();
    for (int64_t i = count - 1; i >= 0; i--) {
        out = lambda_cons(lambda_box_int((int64_t)a->edges[start + 1 + i]), out);
    }
    arena_unlock(a);
    return out;
}

void lambda_arena_free(AdtArena *a) {
    if (!a) return;
    if (getenv("LAMBDA_ARENA_STATS")) {
        int64_t peak = a->peak_count > a->count ? a->peak_count : a->count;
        fprintf(stderr,
                "arena rows: %lld peak=%lld allocs=%lld fresh=%lld "
                "reclaims=%lld reused=%lld free=%lld dropped=%lld "
                "limit=%lld frame_limit=%lld\n",
                (long long)a->count, (long long)peak,
                (long long)a->alloc_count, (long long)a->fresh_count,
                (long long)a->reclaim_count, (long long)a->reuse_count,
                (long long)a->free_count, (long long)a->dropped_rows,
                (long long)lambda_arena_row_limit, (long long)a->frame_limit);
    }
    for (int64_t i = 0; i < a->retired_words_count; i++)
        free(a->retired_words[i]);
    free(a->retired_words);
    for (int64_t i = 0; i < a->retired_edges_count; i++)
        free(a->retired_edges[i]);
    free(a->retired_edges);
    free(a->rcs);
    free(a->words);
    free(a->edges);
    free(a);
}

int64_t lambda_adt_tag(Value *v) {
    if (!v || v->tag != TAG_CONS) fail_type("ADT", v);
    Value *tag = (Value *)(intptr_t)v->i;
    return lambda_get_int(tag);
}

Value *lambda_adt_field(Value *v, int64_t index) {
    if (index < 0) fail("ADT field index must be non-negative");
    Value *cur = v;
    lambda_retain(cur);
    for (int64_t i = 0; i <= index; i++) {
        if (!cur || cur->tag != TAG_CONS) {
            lambda_release(cur);
            fail("ADT field index out of bounds");
        }
        Value *tail = (Value *)cur->p;
        lambda_retain(tail);
        lambda_release(cur);
        cur = tail;
    }
    Value *field = (Value *)(intptr_t)cur->i;
    lambda_retain(field);
    lambda_release(cur);
    return field;
}
